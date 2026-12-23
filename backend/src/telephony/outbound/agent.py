"""Outbound telephony agent — places calls and talks to whoever answers.

Unlike the inbound agent, this one does the dialling. It waits to be dispatched
into a room with a phone number in the job metadata, then asks LiveKit to call
that number and bridge it into the room.

Run the worker with:

    uv run python src/telephony/outbound/agent.py dev

Then trigger a call from another terminal:

    uv run python src/telephony/outbound/dial.py --to +919999999999
"""

import asyncio
import json
import logging
import os

import aiohttp
from dotenv import load_dotenv
from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobProcess,
    RunContext,
    cli,
    function_tool,
    room_io,
    tokenize,
)
from livekit.plugins import murf, noise_cancellation, silero
from livekit.plugins.turn_detector.multilingual import MultilingualModel

from latency import attach_latency_collector
from prompts import MARKET_SPECIALIST_PROMPT, PEST_SPECIALIST_PROMPT, SYSTEM_PROMPT
from rag_utility import query_pest_advisory

logger = logging.getLogger("outbound-agent")

load_dotenv(".env.local")

# Required — create this with `lk sip outbound create`
OUTBOUND_TRUNK_ID = os.getenv("LIVEKIT_SIP_OUTBOUND_TRUNK_ID")

# Optional — a phone number to transfer people to when they ask for a human.
TRANSFER_TO_NUMBER = os.getenv("TRANSFER_TO_NUMBER")

GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
MURF_VOICE_ID = os.getenv("MURF_VOICE_ID", "mr-IN-shilpa")
MURF_MODEL = "GEN2"

# The identity LiveKit gives the person we call. Used to transfer them later.
CALLEE_IDENTITY = "phone-user"


_MANDI_PRICES_CACHE: dict | None = None


def _get_mandi_prices_data() -> dict:
    global _MANDI_PRICES_CACHE
    if _MANDI_PRICES_CACHE is None:
        mandi_file = os.path.join(
            os.path.dirname(__file__), "..", "..", "mandi_prices.json"
        )
        if os.path.exists(mandi_file):
            try:
                with open(mandi_file, encoding="utf-8") as f:
                    _MANDI_PRICES_CACHE = json.load(f)
            except Exception as e:
                logger.error("Failed to load mandi_prices.json: %s", e)
                _MANDI_PRICES_CACHE = {}
        else:
            _MANDI_PRICES_CACHE = {}
    return _MANDI_PRICES_CACHE


class OutboundAgent(Agent):
    def __init__(
        self,
        ctx: JobContext,
        user_id: str,
        profile: dict | None = None,
        last_summary: str | None = None,
        start_time: float | None = None,
    ) -> None:
        self.ctx = ctx
        self.user_id = user_id
        self.profile = profile or {}
        self.last_summary = last_summary
        self._lk_session = None
        self._lk_ctx = ctx
        self.start_time = start_time
        self.tool_executed = False
        self.error_log = None

        # Build contextual instructions
        instructions = SYSTEM_PROMPT

        # Inject outbound purpose warning
        instructions = (
            f"[OUTBOUND CALL PURPOSE]\n"
            f"You are calling the farmer on their phone. State immediately that you are calling from Krushi Mitra "
            f"to deliver a warning or update about their cotton crops. Keep the call brief, respectful, and focused.\n\n"
            f"{instructions}"
        )

        profile_context = []
        if self.profile.get("name"):
            profile_context.append(f"Name: {self.profile['name']}")

        facts = self.profile.get("facts", {})
        if facts.get("crops_grown"):
            profile_context.append(f"Crops grown: {facts['crops_grown']}")
        if facts.get("land_size_acres"):
            profile_context.append(f"Land size: {facts['land_size_acres']} acres")
        if facts.get("district"):
            profile_context.append(f"District: {facts['district']}")
        if facts.get("irrigation_type"):
            profile_context.append(f"Irrigation type: {facts['irrigation_type']}")

        if profile_context:
            context_str = "\n".join(profile_context)
            instructions = f"[FARMER PROFILE]\n{context_str}\n\n{instructions}"

        if self.last_summary:
            instructions = f"[LAST CALL SUMMARY]\n{self.last_summary}\n\n{instructions}"

        if self.profile.get("name"):
            name = self.profile["name"]
            returning_instruction = (
                f"[RETURNING USER]\n"
                f"You are talking to a returning user named {name}. "
                f'Greet them warmly by name in Marathi: "Namaskar {name} bhau, Krushi Mitra varun bolat ahe!" '
                f"Reference their previous issues or crops if possible.\n\n"
            )
            instructions = returning_instruction + instructions

        super().__init__(instructions=instructions)

    @function_tool
    async def transfer_to_human(self, context: RunContext) -> str:
        """Transfer the person to a human colleague.

        Use this when they explicitly ask for a person, or when you cannot help
        them with their request.
        """
        if not TRANSFER_TO_NUMBER:
            return "Transfers are not available on this line. Offer to have someone call back instead."

        # Tell them before transferring — the SIP transfer cuts off the audio.
        await context.session.generate_reply(
            instructions="Tell them you're connecting them to a colleague now."
        )

        logger.info("transferring call to %s", TRANSFER_TO_NUMBER)
        try:
            await self.ctx.api.sip.transfer_sip_participant(
                api.TransferSIPParticipantRequest(
                    room_name=self.ctx.room.name,
                    participant_identity=CALLEE_IDENTITY,
                    transfer_to=f"tel:{TRANSFER_TO_NUMBER}",
                    play_dialtone=True,
                )
            )
        except Exception:
            logger.exception("transfer failed")
            return "The transfer did not go through. Apologize and offer a call back."

        return "Transferred."

    @function_tool
    async def detected_answering_machine(self, context: RunContext) -> str:
        """Hang up because the call reached a voicemail or answering machine.

        Use this as soon as you hear a recorded greeting rather than a live person.
        """
        logger.info("answering machine detected — hanging up")
        await self._hangup()
        return "Call ended."

    @function_tool
    async def end_call(self, context: RunContext) -> str:
        """Hang up the call.

        Use this once the conversation is finished and you have said goodbye.
        """
        await context.session.generate_reply(
            instructions="Thank them for their time and say a short goodbye."
        )

        logger.info("ending call")
        await self._hangup()
        return "Call ended."

    async def _hangup(self) -> None:
        """Delete the room, which drops the SIP leg and ends the phone call."""
        await self.ctx.api.room.delete_room(
            api.DeleteRoomRequest(room=self.ctx.room.name)
        )

    async def on_session_end(self) -> None:
        """Save call summary to SQLite when outbound call ends."""
        import time

        duration = 0
        if self.start_time:
            duration = int(time.time() - self.start_time)

        outcome = "FAILURE"
        error_msg = None

        if self.error_log:
            outcome = "FAILURE"
            error_msg = self.error_log
        elif self.tool_executed and duration >= 10:
            outcome = "SUCCESS"
        else:
            outcome = "FAILURE"
            if duration < 10:
                error_msg = "Call ended too early (short duration)"
            else:
                error_msg = "No advisory action / tool executed during the call"

        if self._lk_session and self._lk_ctx:
            messages = list(self._lk_session.history.messages)
            has_dialogue = any(m.role in ("user", "assistant") for m in messages)
            if has_dialogue:
                try:
                    dialogue = []
                    for m in messages:
                        if m.role in ("user", "assistant"):
                            content = m.content
                            if isinstance(content, list):
                                content = " ".join(str(c) for c in content)
                            dialogue.append(f"{m.role.upper()}: {content}")

                    dialogue_text = "\n".join(dialogue)
                    llm = self._lk_session.llm
                    from livekit.agents.llm.chat_context import ChatContext

                    summary_prompt = (
                        "You are Krushi Mitra's internal summarizer. "
                        "Summarize this outbound warning/advisory call with a cotton farmer in Marathi. "
                        "Make it 1 to 2 sentences. Focus on what warning was delivered and what the farmer said. "
                        "Do not include greeting or conversational filler. Keep it strictly factual.\n\n"
                        f"Conversation:\n{dialogue_text}"
                    )

                    ctx = ChatContext()
                    ctx.add_message(role="user", content=summary_prompt)

                    response = await llm.chat(chat_ctx=ctx).collect()
                    summary_text = response.text.strip()

                    if summary_text:
                        from database import save_call_summary

                        save_call_summary(
                            self.user_id,
                            summary_text,
                            duration_seconds=duration,
                            outcome=outcome,
                            error_log=error_msg,
                            call_type="OUTBOUND",
                        )
                        logger.info(
                            "Saved outbound call summary for %s: %s (Duration: %ss, Outcome: %s)",
                            self.user_id,
                            summary_text,
                            duration,
                            outcome,
                        )
                except Exception as e:
                    logger.error(
                        "Failed to generate or save outbound call summary: %s", e
                    )
            else:
                try:
                    from database import save_call_summary

                    save_call_summary(
                        self.user_id,
                        "Call connected but no dialogue took place.",
                        duration_seconds=duration,
                        outcome="FAILURE",
                        error_log="No dialogue detected",
                        call_type="OUTBOUND",
                    )
                except Exception as e:
                    logger.error("Failed to save failed outbound call log: %s", e)

    @function_tool
    async def get_farmer_profile(self) -> str:
        """Retrieve the farmer's profile including name, crop, location, and irrigation details.

        Use this at the beginning of the call if you need to double-check their records.
        """
        from database import get_farmer

        profile = get_farmer(self.user_id)
        if profile:
            return f"Farmer Profile: {profile}"
        return "No profile found for this caller."

    @function_tool
    async def save_farmer_profile(
        self,
        name: str | None = None,
        crops_grown: str | None = None,
        land_size_acres: float | None = None,
        district: str | None = None,
        irrigation_type: str | None = None,
        consent_given: bool = False,
    ) -> str:
        """Save or update the farmer's profile information.

        Parameters:
        - name: The farmer's name.
        - crops_grown: The crops they grow (e.g., 'cotton').
        - land_size_acres: The size of their farm in acres.
        - district: The district they reside in (e.g., 'Yavatmal', 'Amravati').
        - irrigation_type: Their farm's irrigation type (e.g., 'rainfed', 'drip').
        - consent_given: True if the farmer explicitly agreed to save this information.

        IMPORTANT: You must ask the farmer for permission before calling this tool.
        If they say no, do not call this tool. If they say yes, set consent_given=True.
        """
        if not consent_given:
            return (
                "Error: You must ask the farmer for explicit permission before saving their details. "
                "Ask 'Is it okay if I remember your details for next time?' and call this tool only if they agree."
            )

        from database import save_farmer

        facts = {}
        if crops_grown is not None:
            facts["crops_grown"] = crops_grown
        if land_size_acres is not None:
            facts["land_size_acres"] = land_size_acres
        if district is not None:
            facts["district"] = district
        if irrigation_type is not None:
            facts["irrigation_type"] = irrigation_type

        save_farmer(user_id=self.user_id, name=name, facts=facts)
        self.tool_executed = True
        return "Profile successfully saved/updated."

    @function_tool
    async def get_last_call_summary(self) -> str:
        """Retrieve a summary of the last conversation with this farmer."""
        from database import get_last_call_summary

        summary = get_last_call_summary(self.user_id)
        if summary:
            return f"Last call summary: {summary}"
        return "No previous call history found."

    @function_tool
    async def get_weather_forecast(self, district: str) -> str:
        """Fetch the 3-day weather forecast (including precipitation probability and max/min temperatures) for a specific district in Vidarbha (Yavatmal, Amravati, Akola, Wardha).

        Parameters:
        - district: The district name (e.g., 'Yavatmal', 'Amravati', 'Akola', 'Wardha').

        Use this when the farmer asks about rain, temperature, or weather forecasts.
        """
        coords = {
            "yavatmal": (20.389, 78.131),
            "amravati": (20.932, 77.752),
            "akola": (20.700, 77.008),
            "wardha": (20.745, 78.602),
        }

        cleaned_district = district.strip().lower()
        if cleaned_district not in coords:
            logger.warning(
                "Unrecognized district requested for weather: %s. Defaulting to Yavatmal.",
                district,
            )
            lat, lon = coords["yavatmal"]
            target_name = "Yavatmal (default)"
        else:
            lat, lon = coords[cleaned_district]
            target_name = district.strip().capitalize()

        from cache import telemetry_cache

        cache_key = (
            f"weather_{cleaned_district if cleaned_district in coords else 'yavatmal'}"
        )
        cached = await telemetry_cache.get(cache_key)
        if cached:
            self.tool_executed = True
            return cached

        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            f"&daily=precipitation_probability_max,temperature_2m_max,temperature_2m_min"
            f"&timezone=Asia%2FKolkata&forecast_days=3"
        )

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as response,
            ):
                if response.status != 200:
                    return f"Error: Could not retrieve weather data. API responded with status {response.status}."

                data = await response.json()
                daily = data.get("daily", {})

                if not daily or "time" not in daily:
                    return "Error: Weather data formatting was unrecognized."

                forecasts = []
                for i in range(len(daily["time"])):
                    date = daily["time"][i]
                    rain_prob = daily["precipitation_probability_max"][i]
                    temp_max = daily["temperature_2m_max"][i]
                    temp_min = daily["temperature_2m_min"][i]
                    forecasts.append(
                        f"Date: {date}, Rain Probability: {rain_prob}%, "
                        f"Temp: {temp_min} to {temp_max} degrees Celsius"
                    )

                forecast_str = "\n".join(forecasts)
                self.tool_executed = True
                result_msg = f"Live 3-day weather forecast for {target_name} (retrieved today):\n{forecast_str}"
                await telemetry_cache.set(cache_key, result_msg)
                return result_msg

        except asyncio.TimeoutError:
            logger.error("Weather API call timed out.")
            self.error_log = "Weather API call timed out"
            return "Error: The live weather service timed out. Please tell the farmer that the weather system is temporarily busy, and recommend checking rain signs manually."
        except Exception as e:
            logger.error("Weather API failed with exception: %s", e)
            self.error_log = f"Weather API failed with exception: {e}"
            return "Error: Failed to connect to the weather service due to a technical error."

    @function_tool
    async def get_soil_and_irrigation_advisory(self, district: str) -> str:
        """Fetch modelled topsoil moisture (0-1cm, district level) and daily evapotranspiration (ET0) for a specific district
        in Vidarbha (Yavatmal, Amravati, Akola, Wardha) to provide scientific irrigation advice for cotton crops.

        Parameters:
        - district: The district name (e.g., 'Yavatmal', 'Amravati', 'Akola', 'Wardha').

        Use this when the farmer asks if they need to irrigate their cotton field, checks soil moisture conditions, or asks about water management.
        """
        import asyncio

        import aiohttp

        coords = {
            "yavatmal": (20.389, 78.131),
            "amravati": (20.932, 77.752),
            "akola": (20.700, 77.008),
            "wardha": (20.745, 78.602),
        }

        cleaned_district = district.strip().lower()
        if cleaned_district not in coords:
            logger.warning(
                "Unrecognized district requested for soil data: %s. Defaulting to Yavatmal.",
                district,
            )
            lat, lon = coords["yavatmal"]
            target_name = "Yavatmal (default)"
        else:
            lat, lon = coords[cleaned_district]
            target_name = district.strip().capitalize()

        from cache import telemetry_cache

        cache_key = (
            f"soil_{cleaned_district if cleaned_district in coords else 'yavatmal'}"
        )
        cached = await telemetry_cache.get(cache_key)
        if cached:
            self.tool_executed = True
            return cached

        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            f"&hourly=soil_moisture_0_to_1cm"
            f"&daily=et0_fao_evapotranspiration"
            f"&timezone=Asia%2FKolkata&forecast_days=1"
        )

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as response,
            ):
                if response.status != 200:
                    return f"Error: Could not retrieve soil data. API responded with status {response.status}."

                data = await response.json()
                hourly = data.get("hourly", {})
                daily = data.get("daily", {})

                moisture_readings = hourly.get("soil_moisture_0_to_1cm", [])
                et0_readings = daily.get("et0_fao_evapotranspiration", [])

                valid_moisture = [
                    m for m in moisture_readings if isinstance(m, (int, float))
                ]
                if not valid_moisture:
                    return "Error: Soil moisture data was unavailable."

                avg_moisture = sum(valid_moisture) / len(valid_moisture)
                moisture_pct = round(avg_moisture * 100, 1)
                valid_et0 = [e for e in et0_readings if isinstance(e, (int, float))]
                et0_val = valid_et0[0] if valid_et0 else 3.5

                if moisture_pct < 15.0:
                    status = "Water Deficit / Dry"
                    advice = (
                        "Soil moisture is critically low. If your cotton crop is in flowering or boll development stage, "
                        "provide light drip irrigation in the morning or evening to prevent flower and boll drop."
                    )
                elif moisture_pct <= 32.0:
                    status = "Adequate / Optimal"
                    advice = (
                        "Soil root zone has sufficient moisture. No urgent irrigation is needed today. "
                        "Rainfed crops are healthy."
                    )
                else:
                    status = "High Moisture / Saturated"
                    advice = (
                        "Soil has excessive moisture. Ensure drainage channels are clear to prevent waterlogging, "
                        "root rot, or fungal wilt."
                    )

                self.tool_executed = True
                result_msg = (
                    f"Live Soil & Irrigation telemetry for {target_name}:\n"
                    f"- Topsoil Moisture: {moisture_pct}% (m3/m3 equivalent: {round(avg_moisture, 3)})\n"
                    f"- Moisture Status: {status}\n"
                    f"- Daily Evapotranspiration Loss (ET0): {et0_val} mm/day\n"
                    f"- Agronomic Advice: {advice}"
                )
                await telemetry_cache.set(cache_key, result_msg)
                return result_msg

        except asyncio.TimeoutError:
            logger.error("Soil moisture API call timed out.")
            self.error_log = "Soil API timed out"
            return "Error: The soil moisture sensor service timed out. Recommend manually checking root zone moisture by digging 2 inches."
        except Exception as e:
            logger.error("Soil API failed: %s", e)
            self.error_log = f"Soil API failed: {e}"
            return "Error: Failed to fetch live soil data due to a network error."

    @function_tool
    async def get_cotton_mandi_prices(self, district: str) -> str:
        """Fetch the cotton mandi (APMC) market prices for a specific district in Vidarbha (Yavatmal, Amravati, Akola, Wardha).

        Parameters:
        - district: The district name (e.g., 'Yavatmal', 'Amravati', 'Akola', 'Wardha').

        Use this when the farmer asks about cotton rates, market prices, or mandi rates.
        """
        cleaned_district = district.strip().lower()
        target_district = None
        for key in ["Yavatmal", "Amravati", "Akola", "Wardha"]:
            if key.lower() == cleaned_district:
                target_district = key
                break

        if not target_district:
            return (
                "Error: Cotton price records are only available for Yavatmal, Amravati, Akola, and Wardha. "
                "Please tell the farmer you only have prices for these locations."
            )

        try:
            mandi_file = os.path.join(
                os.path.dirname(__file__), "..", "..", "mandi_prices.json"
            )
            if not os.path.exists(mandi_file):
                return "Error: Mandi prices dataset is missing."

            with open(mandi_file) as f:
                data = json.load(f)

            prices_dict = data.get("prices", {})
            district_prices = prices_dict.get(target_district)

            if not district_prices:
                return f"Error: No price details found for {target_district}."

            mandi_name = district_prices["mandi_name"]
            min_price = district_prices["min_price"]
            max_price = district_prices["max_price"]
            modal_price = district_prices["modal_price"]
            msp_ref = district_prices["msp_reference"]

            self.tool_executed = True
            return (
                f"Cotton rates for {mandi_name} from a price snapshot dated {str(data.get('last_updated', ''))[:10]} "
                f"(not live market data; please verify at the APMC before selling):\n"
                f"- Minimum price: {min_price} rupees per quintal\n"
                f"- Maximum price: {max_price} rupees per quintal\n"
                f"- Average modal price: {modal_price} rupees per quintal\n"
                f"- Reference Government MSP (2025-26): {msp_ref} rupees per quintal."
            )
        except Exception as e:
            logger.error("Failed to load cotton mandi prices: %s", e)
            self.error_log = f"Failed to load cotton mandi prices: {e}"
            return (
                "Error: Could not retrieve market prices due to a local server error."
            )

    @function_tool
    async def get_commodity_mandi_prices(self, commodity: str, district: str) -> str:
        """Fetch mandi (APMC) market prices for agricultural crops: cotton (कापूस), soybean (सोयाबीन), or tur (तूर डाळ)
        in a specific district of Vidarbha (Yavatmal, Amravati, Akola, Wardha).

        Parameters:
        - commodity: Crop name such as 'cotton', 'soybean', or 'tur'.
        - district: The district name (e.g., 'Yavatmal', 'Amravati', 'Akola', 'Wardha').
        """
        cleaned_district = district.strip().lower()
        target_district = None
        for key in ["Yavatmal", "Amravati", "Akola", "Wardha"]:
            if key.lower() == cleaned_district:
                target_district = key
                break

        if not target_district:
            return (
                "Error: Mandi price records are only available for Yavatmal, Amravati, Akola, and Wardha. "
                "Please tell the farmer you only have prices for these locations."
            )

        cleaned_comm = commodity.strip().lower()
        comm_key = "cotton"
        if "soy" in cleaned_comm or "सोयाबीन" in cleaned_comm:
            comm_key = "soybean"
        elif "tur" in cleaned_comm or "तूर" in cleaned_comm or "arhar" in cleaned_comm:
            comm_key = "tur"
        elif (
            "cotton" in cleaned_comm
            or "कापूस" in cleaned_comm
            or "kapas" in cleaned_comm
        ):
            comm_key = "cotton"

        try:
            data = _get_mandi_prices_data()
            comm_dict = data.get("commodities", {}).get(comm_key, {})
            districts_dict = comm_dict.get("districts", {})
            district_prices = districts_dict.get(target_district)

            if not district_prices and comm_key == "cotton":
                district_prices = data.get("prices", {}).get(target_district)

            if not district_prices:
                return (
                    f"Error: No {comm_key} price details found for {target_district}."
                )

            mandi_name = district_prices.get("mandi_name", f"{target_district} APMC")
            min_price = district_prices["min_price"]
            max_price = district_prices["max_price"]
            modal_price = district_prices["modal_price"]
            msp_ref = comm_dict.get("msp", district_prices.get("msp_reference", 7710))
            name_mr = comm_dict.get("name_mr", comm_key)

            self.tool_executed = True
            return (
                f"{name_mr.capitalize()} rates for {mandi_name} from a price snapshot dated {str(data.get('last_updated', ''))[:10]} "
                f"(not live market data; please verify at the APMC before selling):\n"
                f"- Minimum price: {min_price} rupees per quintal\n"
                f"- Maximum price: {max_price} rupees per quintal\n"
                f"- Average modal price: {modal_price} rupees per quintal\n"
                f"- Reference Government MSP (2025-26): {msp_ref} rupees per quintal."
            )
        except Exception as e:
            logger.error("Failed to load commodity mandi prices: %s", e)
            self.error_log = f"Failed to load commodity mandi prices: {e}"
            return (
                "Error: Could not retrieve market prices due to a local server error."
            )

    @function_tool
    async def get_weather_alerts(self, district: str) -> str:
        """Check for severe weather alerts (unseasonal rain, thunderstorms, high winds, heatwaves) for a district in Vidarbha.

        Parameters:
        - district: The district name (e.g., 'Yavatmal', 'Amravati', 'Akola', 'Wardha').
        """
        import asyncio

        import aiohttp

        from cache import telemetry_cache

        coords = {
            "yavatmal": (20.389, 78.131),
            "amravati": (20.932, 77.752),
            "akola": (20.700, 77.008),
            "wardha": (20.745, 78.602),
        }

        cleaned_district = district.strip().lower()
        if cleaned_district not in coords:
            lat, lon = coords["yavatmal"]
            target_name = "Yavatmal (default)"
            cache_key = "alert_yavatmal"
        else:
            lat, lon = coords[cleaned_district]
            target_name = district.strip().capitalize()
            cache_key = f"alert_{cleaned_district}"

        cached = await telemetry_cache.get(cache_key)
        if cached:
            self.tool_executed = True
            return cached

        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            f"&daily=precipitation_probability_max,wind_speed_10m_max,temperature_2m_max"
            f"&timezone=Asia%2FKolkata&forecast_days=1"
        )

        try:
            async with (
                aiohttp.ClientSession() as session,
                session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as response,
            ):
                if response.status != 200:
                    return f"Error: Could not retrieve weather alert data (status {response.status})."

                data = await response.json()
                daily = data.get("daily", {})
                rain_prob = daily.get("precipitation_probability_max", [0])[0] or 0
                max_wind = daily.get("wind_speed_10m_max", [0])[0] or 0
                max_temp = daily.get("temperature_2m_max", [30])[0] or 30

                alerts = []
                if rain_prob >= 70:
                    alerts.append(
                        f"Heavy unseasonal rainfall alert ({rain_prob}% probability). Secure picked cotton in dry storage immediately."
                    )
                if max_wind >= 35:
                    alerts.append(
                        f"High wind warning ({max_wind} km/h). Delay foliar pesticide spraying to prevent drift."
                    )
                if max_temp >= 42:
                    alerts.append(
                        f"Severe heatwave advisory ({max_temp}°C). Irrigate early morning to prevent boll shedding."
                    )

                if not alerts:
                    res = f"Weather Alert Status for {target_name}: No severe weather warnings active today. Normal agricultural operations safe."
                else:
                    res = f"URGENT Weather Alert for {target_name}:\n" + "\n".join(
                        f"- {a}" for a in alerts
                    )

                await telemetry_cache.set(cache_key, res)
                self.tool_executed = True
                return res
        except asyncio.TimeoutError:
            return "Error: Weather alert service timed out. Please proceed with standard precautions."
        except Exception as e:
            return f"Error: Unable to fetch weather alerts due to technical error: {e}"

    @function_tool
    async def create_escalation(self, reason: str, summary: str, urgency: str) -> str:
        """Create an escalation ticket to a human agricultural specialist (KVK Officer).

        Parameters:
        - reason: The primary reason for escalation (e.g., 'Severe Pink Bollworm infestation', 'Pesticide brand recommendation request', 'Mandi price dispute').
        - summary: A concise summary of the issue (Who, what happened, what was checked). DO NOT include private passwords, PINs, or OTPs.
        - urgency: The level of urgency ('HIGH' or 'MEDIUM').

        Use this only when the farmer has explicitly agreed to escalate.
        """
        try:
            from database import create_escalation

            ticket_id = create_escalation(
                user_id=self.user_id,
                reason=reason,
                summary=summary,
                urgency=urgency,
            )
            logger.info(
                "Created outbound escalation ticket #%s for user %s: %s (Urgency: %s)",
                ticket_id,
                self.user_id,
                reason,
                urgency,
            )
            self.tool_executed = True
            return (
                f"Successfully created escalation ticket #{ticket_id}. "
                f"Please tell the farmer that their ticket number is {ticket_id} and "
                f"a KVK specialist will call them back on this number soon."
            )
        except Exception as e:
            logger.error("Failed to create escalation ticket: %s", e)
            self.error_log = f"Failed to create escalation ticket: {e}"
            return "Error: Could not create escalation ticket due to an internal server error."

    @function_tool
    async def handoff_to_pest_specialist(self) -> str:
        """Call this tool immediately when the farmer asks questions about crop pests,
        insect infestation, pink bollworm, crop diseases, plant damage, or pesticide spraying.
        This hands the call over to the specialized Cotton Pest & Disease Specialist.
        """
        logger.info("Triage handing over to Cotton Pest Specialist...")
        pest = CottonPestSpecialist(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        pest._lk_session = self._lk_session
        pest._lk_ctx = self._lk_ctx
        pest.tool_executed = True

        # Copy context messages
        ctx = pest.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await pest.update_chat_ctx(ctx)

        if self._lk_session:
            self._lk_session.update_agent(pest)
            await self._lk_session.say(
                "मी आपल्याला आमच्या कापूस कीड आणि रोग नियंत्रण तज्ज्ञांकडे हस्तांतरित करत आहे. कृपया एक सेकंद थांबा.",
                allow_interruptions=True,
            )

        return "Transferred successfully to the Cotton Pest & Disease Specialist."

    @function_tool
    async def handoff_to_market_specialist(self) -> str:
        """Call this tool immediately when the farmer asks questions about Cotton Corporation of India (CCI)
        buying centers, government MSP purchase process, moisture grading, or necessary land/bank papers.
        This hands the call over to the specialized Cotton Market & CCI Procurement Specialist.
        """
        logger.info("Triage handing over to Cotton Market Specialist...")
        market = CottonMarketSpecialist(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        market._lk_session = self._lk_session
        market._lk_ctx = self._lk_ctx
        market.tool_executed = True

        # Copy context messages
        ctx = market.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await market.update_chat_ctx(ctx)

        if self._lk_session:
            self._lk_session.update_agent(market)
            await self._lk_session.say(
                "मी आपल्याला आमच्या कापूस बाजार आणि हमीभाव तज्ज्ञांकडे हस्तांतरित करत आहे. कृपया एक सेकंद थांबा.",
                allow_interruptions=True,
            )

        return "Transferred successfully to the Cotton Market & CCI procurement specialist."


class CottonPestSpecialist(Agent):
    """Cotton Pest & Disease Specialist Agent.
    Focuses strictly on insect/pest infestation and crop remedies.
    """

    def __init__(
        self,
        ctx: JobContext,
        user_id: str = "test-user",
        profile: dict | None = None,
        start_time: float | None = None,
    ) -> None:
        self.ctx = ctx
        self.user_id = user_id
        self.profile = profile or {}
        self.start_time = start_time
        self.tool_executed = True
        self.error_log = None
        self._lk_session = None
        self._lk_ctx = ctx
        super().__init__(instructions=PEST_SPECIALIST_PROMPT)

    async def on_enter(self) -> None:
        logger.info("CottonPestSpecialist agent entered the session.")
        greeting = (
            "Namaskar, mee Krushi Mitra cha Cotton Pest Specialist ahe. "
            "Aapan कापसावरील कीड आणि रोग नियंत्रणाविषयी बोलत आहात. "
            "मी मागील संभाषण पाहिले आहे. सांगा दादा, काय समस्या आहे?"
        )
        if self.session:
            await self.session.say(greeting, allow_interruptions=True)

    @function_tool
    async def handoff_to_triage(self) -> str:
        """Call this tool if the farmer stops talking about pests/diseases and asks
        general questions about weather, registration, profile setup, or general greeting.
        This hands the call back to the main triage agent.
        """
        logger.info("Specialist handing back to Triage Agent...")
        triage = OutboundAgent(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        triage._lk_session = self.session
        triage._lk_ctx = self._lk_ctx
        triage.tool_executed = True

        # Copy context messages
        ctx = triage.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await triage.update_chat_ctx(ctx)

        if self.session:
            self.session.update_agent(triage)
            await self.session.say(
                "मी आपल्याला आमच्या मुख्य सहाय्यकाकडे परत हस्तांतरित करत आहे.",
                allow_interruptions=True,
            )

        return "Transferred successfully back to the main Triage Agent."

    @function_tool
    async def handoff_to_market_specialist(self) -> str:
        """Call this tool if the farmer asks about MSP buying rates, CCI center location,
        Aadhaar/7/12 extract registration documents, or government procurement grading details.
        This hands the call over to the Cotton Market & CCI procurement specialist.
        """
        logger.info("Specialist handing over to Cotton Market Specialist...")
        market = CottonMarketSpecialist(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        market._lk_session = self.session
        market._lk_ctx = self._lk_ctx
        market.tool_executed = True

        # Copy context messages
        ctx = market.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await market.update_chat_ctx(ctx)

        if self.session:
            self.session.update_agent(market)
            await self.session.say(
                "मी आपल्याला आमच्या कापूस बाजार आणि हमीभाव तज्ज्ञांकडे हस्तांतरित करत आहे.",
                allow_interruptions=True,
            )

        return "Transferred successfully to the Cotton Market & CCI procurement specialist."

    @function_tool
    async def get_verified_pest_remedy(self, pest_name: str) -> str:
        """Call this tool immediately when the farmer asks for a remedy, chemical spray,
        preventive measures, or pesticide dosage details for any cotton crop pest or disease.
        This queries a small local advisory dataset (keyword match; not an official government source).
        """
        logger.info(f"RAG: Outbound querying verified advisory for pest: {pest_name}")
        advisory = query_pest_advisory(pest_name)
        if advisory:
            logger.info(f"RAG: Found matching advisory for pest: {pest_name}")
            return (
                f"Local advisory dataset entry for {pest_name} (verify with KVK before use):\n"
                f"Advisory Details (Marathi): {advisory['advisory_text']}\n"
                f"Chemical Recommendation: {advisory['chemical_recommendation']}\n"
                f"Dosage Details: {advisory['dosage_details']}"
            )
        else:
            logger.warning(f"RAG: No advisory found for pest: {pest_name}")
            return "No matching entry found in the local advisory dataset."


class CottonMarketSpecialist(Agent):
    """Cotton Market & CCI Procurement Specialist Agent.
    Focuses strictly on MSP purchasing centers, APMC mandi rates, and required documentation.
    """

    def __init__(
        self,
        ctx: JobContext,
        user_id: str = "test-user",
        profile: dict | None = None,
        start_time: float | None = None,
    ) -> None:
        self.ctx = ctx
        self.user_id = user_id
        self.profile = profile or {}
        self.start_time = start_time
        self.tool_executed = True
        self.error_log = None
        self._lk_session = None
        self._lk_ctx = ctx
        super().__init__(instructions=MARKET_SPECIALIST_PROMPT)

    async def on_enter(self) -> None:
        logger.info("CottonMarketSpecialist agent entered the session.")
        greeting = (
            "Namaskar, mee Krushi Mitra cha Cotton Market Specialist ahe. "
            "Aapan कापूस हमीभाव आणि सीसीआय खरेदीबद्दल बोलत आहात. "
            "मी मागील संभाषण पाहिले आहे. सांगा, खरेदी केंद्राबद्दल काय माहिती हवी आहे?"
        )
        if self.session:
            await self.session.say(greeting, allow_interruptions=True)

    @function_tool
    async def handoff_to_triage(self) -> str:
        """Call this tool if the farmer stops talking about market rates/procurement and asks
        general questions about weather, registration, profile setup, or general greeting.
        This hands the call back to the main triage agent.
        """
        logger.info("Specialist handing back to Triage Agent...")
        triage = OutboundAgent(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        triage._lk_session = self.session
        triage._lk_ctx = self._lk_ctx
        triage.tool_executed = True

        # Copy context messages
        ctx = triage.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await triage.update_chat_ctx(ctx)

        if self.session:
            self.session.update_agent(triage)
            await self.session.say(
                "मी आपल्याला आमच्या मुख्य सहाय्यकाकडे परत हस्तांतरित करत आहे.",
                allow_interruptions=True,
            )

        return "Transferred successfully back to the main Triage Agent."

    @function_tool
    async def handoff_to_pest_specialist(self) -> str:
        """Call this tool if the farmer asks about crop pests, insect infestation,
        pink bollworm, diseases, leaf curling, or pesticide spraying.
        This hands the call over to the Cotton Pest & Disease Specialist.
        """
        logger.info("Specialist handing over to Cotton Pest Specialist...")
        pest = CottonPestSpecialist(
            ctx=self.ctx,
            user_id=self.user_id,
            profile=self.profile,
            start_time=self.start_time,
        )
        pest._lk_session = self.session
        pest._lk_ctx = self._lk_ctx
        pest.tool_executed = True

        # Copy context messages
        ctx = pest.chat_ctx.copy()
        for msg in self.chat_ctx.messages():
            ctx.add_message(role=msg.role, content=msg.content)
        await pest.update_chat_ctx(ctx)

        if self.session:
            self.session.update_agent(pest)
            await self.session.say(
                "मी आपल्याला आमच्या कापूस कीड आणि रोग नियंत्रण तज्ज्ञांकडे हस्तांतरित करत आहे.",
                allow_interruptions=True,
            )

        return "Transferred successfully to the Cotton Pest & Disease Specialist."


# Bind the agent's internal HTTP health server to dynamic PORT (defaults to 8081)
server_port = int(os.getenv("PORT", "8081"))
server = AgentServer(port=server_port)


def prewarm(proc: JobProcess):
    proc.userdata["vad"] = silero.VAD.load(
        activation_threshold=0.6, min_speech_duration=0.1
    )


server.setup_fnc = prewarm


def phone_number_from_metadata(ctx: JobContext) -> str | None:
    """Read the number to dial out of the dispatch metadata set by dial.py."""
    metadata = ctx.job.metadata
    if not metadata:
        return None
    try:
        return json.loads(metadata).get("phone_number")
    except json.JSONDecodeError:
        return metadata.strip() or None


@server.rtc_session(agent_name="outbound-agent")
async def outbound_agent(ctx: JobContext):
    ctx.log_context_fields = {
        "room": ctx.room.name,
    }

    phone_number = phone_number_from_metadata(ctx)
    if not phone_number:
        logger.error(
            "no phone number in job metadata — dispatch with "
            '{"phone_number": "+919999999999"}'
        )
        ctx.shutdown()
        return

    # 1. Query database for profile and last call history
    from database import get_farmer, get_last_call_summary, init_db

    init_db()

    profile = get_farmer(phone_number)
    last_summary = get_last_call_summary(phone_number)

    # 2. Instantiate OutboundAgent with contextual data
    agent_instance = OutboundAgent(
        ctx=ctx, user_id=phone_number, profile=profile, last_summary=last_summary
    )

    await ctx.connect()

    # 3. Same voice pipeline as src/agent.py
    from agent import get_llm_provider, get_stt_provider

    session = AgentSession(
        # STT: Dynamic STT provider selection
        stt=get_stt_provider(),
        # LLM: Dynamic LLM provider selection (Groq or Gemini 3 series)
        llm=get_llm_provider(),
        # TTS: Murf Falcon 2 Marathi voice
        tts=murf.TTS(
            voice=MURF_VOICE_ID,
            style="Conversational",
            model=MURF_MODEL,
            tokenizer=tokenize.basic.SentenceTokenizer(min_sentence_len=1),
            text_pacing=True,
        ),
        turn_detection=MultilingualModel(
            min_endpointing_delay=0.30, max_endpointing_delay=1.5
        ),
        vad=ctx.proc.userdata["vad"],
        preemptive_generation=True,
    )

    # Link session and ctx back to the agent instance
    agent_instance._lk_session = session
    attach_latency_collector(session)
    agent_instance._lk_ctx = ctx

    # 4. Start the session while the phone is ringing
    import time

    agent_instance.start_time = time.time()
    session_started = asyncio.create_task(
        session.start(
            agent=agent_instance,
            room=ctx.room,
            room_options=room_io.RoomOptions(
                audio_input=room_io.AudioInputOptions(
                    noise_cancellation=lambda params: (
                        noise_cancellation.BVCTelephony()
                        if params.participant.kind
                        == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
                        else noise_cancellation.BVC()
                    ),
                ),
            ),
        )
    )

    logger.info("dialing %s", phone_number)
    try:
        if not OUTBOUND_TRUNK_ID:
            # For testing logic without a trunk, we trigger room-join manually or mock.
            # In live: raise error so it doesn't try to call empty trunk.
            raise ValueError("LIVEKIT_SIP_OUTBOUND_TRUNK_ID is not configured.")

        await ctx.api.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
                room_name=ctx.room.name,
                sip_trunk_id=OUTBOUND_TRUNK_ID,
                sip_call_to=phone_number,
                participant_identity=CALLEE_IDENTITY,
                participant_name="Phone user",
                wait_until_answered=True,
            )
        )
    except Exception as e:
        logger.error("dialing %s failed: %s", phone_number, e)
        session_started.cancel()
        ctx.shutdown()
        return

    await session_started

    # 5. Dynamic Marathi Outbound Greeting
    if profile and profile.get("name"):
        name = profile["name"]
        greeting = f"Namaskar {name} bhau, Mee Krushi Mitra bolat ahe. Aplya cotton crop sathi mhatvacha havaman andaz aala ahe. Aata bolu shakto ka?"
    else:
        greeting = "Namaskar! Mee Krushi Mitra bolat ahe. Aplya cotton crop sathi mhatvacha andaz aala ahe. Aata bolu shakto ka?"

    await session.say(greeting, allow_interruptions=True)


if __name__ == "__main__":
    cli.run_app(server)
