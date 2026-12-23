# Krushi Mitra (कृषी मित्र)
### Multilingual Voice AI Prototype for Rural Agriculture

[![LiveKit Agents](https://img.shields.io/badge/Framework-LiveKit%20Agents-002cf2)](https://docs.livekit.io/agents)
[![TTS - Murf Falcon 2](https://img.shields.io/badge/TTS-Murf%20Falcon%202%20GEN2-6366F1)](https://murf.ai/api/docs/text-to-speech-models/falcon-2)
[![LLM - Groq & Gemini 3](https://img.shields.io/badge/LLM-Groq%20%7C%20Gemini%203%20Series-f55036)](https://console.groq.com)
[![STT - Deepgram Nova-3](https://img.shields.io/badge/STT-Deepgram%20Nova--3%20%7C%20Whisper-13EF93)](https://developers.deepgram.com)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Next.js 15](https://img.shields.io/badge/Frontend-Next.js%2015-black?logo=next.js&logoColor=white)](https://nextjs.org/)
[![CI](https://github.com/Saumojit30/Krushi-Mitra/actions/workflows/ci.yml/badge.svg)](https://github.com/Saumojit30/Krushi-Mitra/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

**Krushi Mitra** is a multilingual Voice AI prototype built to help smallholder cotton and cash-crop farmers across the Vidarbha region of Maharashtra, India (covering Yavatmal, Amravati, Akola, and Wardha).

It runs over **WebRTC browser sessions** and, with a carrier SIP trunk configured, **PSTN telephone lines**. It speaks colloquial Marathi, fetches live Open-Meteo weather and modelled topsoil moisture, looks up APMC mandi prices from a dated snapshot dataset against current government MSPs, and hands off between specialist agents. Safety guardrails are prompt-level instructions to the LLM, not deterministic enforcement — see [Known Limitations](#known-limitations).

> **Status:** working prototype, not a production service and not validated with real farmers. Built on the [Murf LiveKit starter](https://github.com/murf-ai/murf-livekit-starter) — most frontend UI components come from that starter; the domain agents, tools, Marathi prompts, farmer memory, telephony variants, and analytics dashboard were added for this project.


## Who would actually use this — my deployment thinking

I built this to explore one question: can a farmer who is not comfortable reading an app get a useful answer by simply talking, in Marathi, on a phone? The prototype answers that part. But I don't think farmers would discover and call a standalone AI number on their own — they already ask the input dealer, the commission agent, WhatsApp groups, the KVK, or the free Kisan Call Centre (1800-180-1551). Information is not the bottleneck; trust, distribution, and who pays are.

So the deployment model I have in mind is not direct-to-farmer:

- **Outbound first.** Farmers are unlikely to call an AI for advice, but an alert call — "heavy rain tomorrow in Yavatmal, don't spray today" — reaches them at the moment it matters. That is why this repo has an outbound telephony agent alongside the inbound one.
- **Through an institution.** An FPO, cooperative bank, input company, or agriculture department already has the farmer list and their trust. They would pay for a Marathi voice layer that handles routine questions at scale, with human experts taking the hard cases through escalation. The farmer never has to "adopt" anything.
- **Missed-call entry.** A farmer gives a missed call (free) and the system calls back — no app, no smartphone, no cost to the farmer. This is how rural phone services are actually used.

What this repo is, then, is the interface layer of that system: the conversation, the tools, the memory, and the handoffs, built and tested end to end. The distribution and trust layer is an organisational problem, and I would rather name it honestly than pretend a demo link solves it.

---

## Technical Highlights

- **Low-latency configuration (target, not yet measured end-to-end)**: Combines pre-warmed Silero VAD (0.6 activation threshold), LiveKit multilingual turn detection (300ms dynamic endpointing), Groq (`openai/gpt-oss-20b`) / Gemini 3 series preemptive token streaming, and Murf Falcon 2 GEN2 single-sentence tokenization (`min_sentence_len=1`).
- **Audio-First Spoken Marathi & Full-Duplex Dialogue**: Generates phonetically spelled Marathi numbers and currencies (*"सात हजार पाचशे रुपये प्रति क्विंटल"* instead of raw symbols `₹7,500`), incorporates regional conversational markers (*"होय"*, *"समजलं"*, *"एकच मिनिट तपासतो"*), and supports instantaneous barge-in interruption recovery.
- **Multi-Agent Specialist Orchestration**: Context-preserving dynamic routing between the **Triage Generalist**, **Cotton Pest Specialist** (Integrated Pest Management backed by a small local advisory dataset), and **Cotton Market Specialist** (APMC rates, MSP benchmarks, and CCI procurement documentation).
- **Agricultural Data Tools**:
  - **Open-Meteo Agricultural API**: Hourly modelled topsoil moisture ($0\text{--}1\text{ cm}$) and FAO-56 Penman-Monteith daily reference evapotranspiration ($\text{ET}_0$) at district level, as an irrigation-timing indicator (not a field sensor).
  - **Multi-Commodity Mandi Rates**: Dated snapshot dataset (not live) of Vidarbha APMC prices for **Cotton (कापूस)**, **Soybean (सोयाबीन)**, and **Tur Dal (तूर डाळ)**, compared against official 2025-26 MSPs. The agent states the snapshot date and tells the farmer to verify at the APMC.
  - **Severe Weather Alerts**: Automated detection of severe precipitation ($>70\%$), high winds ($>35\text{ km/h}$), and extreme heatwaves ($>42^\circ\text{C}$).
- **High-Performance In-Memory Caching**: Zero-dependency, thread-safe asynchronous TTL cache (`AsyncTTLCache`, 30-min window) so repeated weather/soil queries within the window skip the external API call.
- **Telephony Acoustic Conditioning**: Narrow-band `BVCTelephony()` noise suppression tuned for 8kHz PSTN phone lines, actively isolating speech while filtering tractor rumble, pump-set motors, and ambient rural wind noise.
- **Prompt-Level Safety Guardrails** (instructions to the LLM; no deterministic filter yet):
  - **Distress Crisis Protocol**: Immediate cessation of agricultural advice and verbal recitation of the Tele-MANAS helpline (`14416`) upon detecting emotional crisis.
  - **Vendor Neutrality**: Strict ban on private commercial pesticide brand names; prompt instructs generic active ingredients only, no brand names.
  - **Privacy & Consent**: Prompt instructs the agent to warn farmers not to share Aadhaar/OTP/bank details and to ask verbal consent before saving profile facts. (No code-level PII redaction yet.)
- **Resilient Dual-Persistence**: Asynchronous connection layer supporting cloud-managed Supabase PostgreSQL with transparent fallback to local SQLite (`krushi_mitra.db`).
- **Spec-Driven Change Tracking**: Improvements tracked as an **OpenSpec** change proposal (`openspec/changes/voice-agent-improvements/`).

---

## Architecture

The system decouples audio transport, acoustic detection, language inference, domain tools, and speech synthesis into a modular, non-blocking pipeline:

```mermaid
flowchart TD
    subgraph Ingress["1. Telephony and WebRTC Transport"]
        A1["Farmer Mobile (PSTN / 2G / 4G)"] -->|Carrier SIP Trunk| B1["LiveKit SIP Server (DID / Inbound Dispatch)"]
        A2["Web Browser / PWA"] -->|WebRTC Opus Audio| B2["LiveKit Room SFU"]
    end

    subgraph AudioEngine["2. Acoustic Preprocessing and Turn Engine"]
        B1 --> C1["BVCTelephony Noise Canceller (8kHz Narrowband)"]
        B2 --> C2["BVC Standard Noise Canceller (Wideband)"]
        C1 --> D["Silero VAD (activation=0.6, min_speech=100ms)"]
        C2 --> D
        D --> E["MultilingualModel Turn Detector (min_delay=300ms)"]
    end

    subgraph Intelligence["3. Intelligence and Tool Orchestration"]
        E -->|Streaming PCM Audio| F["STT: Deepgram Nova-3 (Sub-250ms) / Whisper-1"]
        F -->|Streamed Tokens + Preemptive Gen| G["LLM: Groq (openai/gpt-oss-20b) / Gemini 3 Series"]
        
        G -->|Async Tool Calls| H["Tool Ecosystem and Async TTL Cache"]
        H -->|Tool Results| G
        H --> I1["Open-Meteo Soil and ET0 API (FAO-56)"]
        H --> I2["Open-Meteo 3-Day Weather API"]
        H --> I3["APMC Mandi Snapshot Dataset (Cotton/Soy/Tur)"]
        H --> I4["KVK Human Escalation Engine"]
        H --> I5["Local Advisory Dataset (4 entries, keyword match)"]
        
        G -->|Single Sentence Token Chunks| J["TTS: Murf Falcon 2 GEN2 (Marathi mr-IN-shilpa)"]
        J -->|Streamed 24kHz Opus Audio| K["Full-Duplex Audio Playback"]
    end

    subgraph Persistence["4. State and Observability"]
        L["Dual Persistence: Supabase Cloud PostgreSQL + Local SQLite"]
        M["Latency Tracker (per-turn logs)"]
    end

    G -->|Save Session Summary| L
    D -->|VAD Latency| M
    G -->|TTFT Latency| M
    J -->|TTFA Latency| M
```

---

## Latency Engineering Budget

The pipeline is configured against a latency budget so calls feel conversational. **These are design targets, not measured results.** Measurement is wired: `backend/src/latency.py` collects LiveKit's per-turn metrics (end-of-utterance delay, LLM TTFT, TTS TTFB) in all three agents and logs a `LATENCY_SUMMARY` line with p50/p95 when a call ends. The first measured call's numbers will replace this budget table:

| Pipeline Stage | Typical Naive Approach | Krushi Mitra Configuration | Budget (target) |
| :--- | :--- | :--- | :---: |
| **Silence / VAD Endpointing** | 800ms – 1,000ms fixed timer | `MultilingualModel(min_endpointing_delay=0.30s)` + Silero VAD | **300 ms** |
| **Turn Overlap (Savings)** | Sequential execution (0ms) | **Preemptive Generation**: LLM starts on tentative speech boundary | **-150 ms** |
| **Speech-to-Text (STT)** | 600ms batch HTTP upload | Deepgram Nova-3 continuous streaming | **~150 ms** |
| **LLM Inference (TTFT)** | 700ms – 1,200ms cloud inference | Groq LPU (`openai/gpt-oss-20b`) / Gemini 3.5 Flash-Lite | **~160 ms** |
| **TTS Chunk Generation** | 600ms full-sentence buffer | Murf Falcon 2 GEN2 streaming (`min_sentence_len=1`) | **~120 ms** |
| **Transport & Audio Decoding** | 100ms HTTP polling | LiveKit WebRTC / SIP UDP audio frame streaming | **~40 ms** |
| **Total Turnaround** | — | **End-to-End Time-to-First-Audio (TTFA)** | **~600 ms target, unmeasured** |

---

## Multi-Agent Domain Architecture

To eliminate prompt bloat and prevent instruction dilution, the system organizes responsibilities across specialized sub-agents:

```mermaid
stateDiagram-v2
    [*] --> TriageAgent: Inbound SIP or WebRTC Connect
    
    TriageAgent --> CottonPestSpecialist: Mention of Pink Bollworm or insect damage
    CottonPestSpecialist --> TriageAgent: Return to general queries, weather, or mandi rates
    
    TriageAgent --> CottonMarketSpecialist: Inquiries on MSP rates, CCI centers, 7/12 land records
    CottonMarketSpecialist --> TriageAgent: Return to general farming queries
    
    CottonPestSpecialist --> HumanKVK: Severe crop loss over 20% with Farmer Consent
    TriageAgent --> HumanKVK: Trade exploitation with Farmer Consent
    
    TriageAgent --> [*]: Call End - Auto-summarize and Sync to DB
```

1. **Krushi Mitra (Triage Agent)**: Handles caller greeting, returning farmer memory injection, modelled soil moisture analysis, snapshot mandi pricing vs MSP, and severe weather warnings.
2. **Cotton Pest Specialist (`CottonPestSpecialist`)**: Focused on Integrated Pest Management (IPM), pheromone traps, light traps, and economic threshold levels (ETL). Queries a small local advisory dataset (4 entries, keyword matching, optional Supabase pgvector path).
3. **Cotton Market Specialist (`CottonMarketSpecialist`)**: Focuses on Cotton Corporation of India (CCI) center selling procedures, 7/12 (*सातबारा*) land records, Aadhaar/bank documents, and moisture discount bands ($8\%\text{--}12\%$).
4. **Context Preservation**: Active sessions transfer `chat_ctx.copy()` across agents so farmers never experience disjointed handoffs or repeat themselves.

---

## Repository Structure

```
.
├── backend/                             # Python voice agent service (LiveKit + Murf Falcon)
│   ├── src/
│   │   ├── agent.py                     # Main voice pipeline entrypoint & KrushiMitra agent
│   │   ├── cache.py                     # AsyncTTLCache in-memory telemetry caching layer
│   │   ├── database.py                  # Dual persistence (Supabase PostgreSQL + SQLite)
│   │   ├── logger.py                    # Stage latency logging & TurnLatency dataclass
│   │   ├── metrics.py                   # Production metrics collector & /healthz probe
│   │   ├── prompts.py                   # System prompts & audio-first phonetic guidelines
│   │   ├── rag_utility.py               # Asynchronous RAG query for CIB pest recommendations
│   │   ├── mandi_prices.json            # Mandi dataset for Cotton, Soybean, and Tur Dal
│   │   └── telephony/                   # Carrier phone-call agents
│   │       ├── inbound/                 # Answers incoming SIP phone calls
│   │       └── outbound/                # Automated campaign alert dialer
│   ├── tests/                           # Test suite (unit tests; LLM-judged integration tests need API keys)
│   │   ├── test_agent.py                # LLM-as-a-judge evaluators
│   │   ├── test_tools.py                # Agricultural tool execution & cache tests
│   │   └── test_performance.py         # Async DB, RAG, and latency tracker tests
│   ├── pyproject.toml                   # Python dependencies managed via uv
│   └── Dockerfile                       # Multi-stage production container build
├── frontend/                            # Next.js 15 WebRTC frontend application
│   ├── app/                             # Pages, layouts, and LiveKit token route
│   ├── components/                      # Agents UI, voice visualizers, and modals
│   ├── app-config.ts                    # Branding, color accents, and voice visualizer config
│   └── package.json                     # Node.js dependencies managed via pnpm
├── openspec/                            # OpenSpec specification governance & proposals
│   └── changes/voice-agent-improvements/# Validated spec proposal, delta specs, and tasks
├── start_app.ps1                        # Monorepo development runner (Windows PowerShell)
├── start_app.sh                         # Monorepo development runner (Linux/macOS)
└── README.md                            # Project showcase documentation
```

---

## Getting Started

### Prerequisites

- **Python**: 3.10+ (managed with [`uv`](https://docs.astral.sh/uv/))
- **Node.js**: 18+ (managed with [`pnpm`](https://pnpm.io/))
- **LiveKit Cloud** account (or local LiveKit Server)
- API Keys: Murf Falcon (`MURF_API_KEY`), Groq (`GROQ_API_KEY`), Deepgram (`DEEPGRAM_API_KEY`), LiveKit (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`).

---

### Step 1: Clone the Repository

```bash
git clone https://github.com/Saumojit30/Krushi-Mitra.git
cd Krushi-Mitra
```

---

### Step 2: Configure Environment Variables

Create `.env.local` in `backend/`:

```env
# LiveKit Cloud
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=your_livekit_api_key
LIVEKIT_API_SECRET=your_livekit_api_secret

# AI Models & Audio Providers
MURF_API_KEY=your_murf_falcon_api_key
MURF_VOICE_ID=mr-IN-shilpa
DEEPGRAM_API_KEY=your_deepgram_api_key
STT_PROVIDER=deepgram

# LLM Provider Configuration ("groq" or "gemini")
LLM_PROVIDER=groq
GROQ_API_KEY=your_groq_api_key
GROQ_MODEL=openai/gpt-oss-20b

# Alternative: Google Gemini 3 Series
GOOGLE_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-3.5-flash-lite

# Optional Database & Telephony Persistence
# SUPABASE_URL=https://your-project.supabase.co
# SUPABASE_KEY=your_supabase_service_key
# LIVEKIT_SIP_OUTBOUND_TRUNK_ID=ST_xxx
# TRANSFER_TO_NUMBER=+91xxxxxxxxxx
```

Create `.env.local` in `frontend/`:

```env
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=your_livekit_api_key
LIVEKIT_API_SECRET=your_livekit_api_secret
AGENT_NAME=krushi-mitra
```

---

### Step 3: Install & Start Services

#### Option A: One-Command Startup

```bash
# Windows
.\start_app.ps1

# Linux / macOS
chmod +x start_app.sh
./start_app.sh
```

#### Option B: Individual Services

```bash
# Terminal 1 — Backend Agent
cd backend
uv sync
uv run python src/agent.py download-files
uv run python src/agent.py dev

# Terminal 2 — Frontend UI
cd frontend
pnpm install
pnpm dev
```

Open **`http://localhost:3000`** in your browser. Click **कॉल सुरू करा (Start Call)** to begin a live voice session.

---

## Telephony Setup (SIP Inbound & Outbound)

Krushi Mitra can be reached from standard mobile and feature phones over the Indian telephone network.

1. **Obtain an Indian DID Phone Number** from a SIP carrier (Twilio, Tata Tele, Exotel).
2. **Deploy an Inbound SIP Trunk** using the provided template:
   ```bash
   cd backend
   lk sip inbound create telephony/inbound/inbound-trunk.json
   ```
3. **Deploy the Inbound Dispatch Rule**:
   ```bash
   lk sip dispatch-rule create telephony/inbound/inbound-dispatch.json
   ```
4. **Launch the Telephony Inbound Worker**:
   ```bash
   uv run python src/telephony/inbound/agent.py dev
   ```

---

## Verification & Testing

The backend test suite covers tools, cache, handoffs, memory, and prompt content. Six LLM-judged integration tests are skipped unless API keys are provided. CI (root `.github/workflows/ci.yml`) runs ruff + the non-integration tests on every push:

```bash
cd backend

# Run the non-integration test suite
uv run pytest -m "not integration" -v

# Run agricultural tools and caching tests
uv run pytest tests/test_tools.py -v

# Run performance and latency tracker tests
uv run pytest tests/test_performance.py -v

# Run code style & linting checks
uv run ruff check .
uv run ruff format --check .

# Validate OpenSpec specifications
openspec validate voice-agent-improvements
```

---

## Ethical & Safety Guardrails (prompt-level)

| Risk Scenario | System Defense & Behavior |
| :--- | :--- |
| **Farmer Suicidal Distress** | Voice pipeline halts farming advice immediately; prompt instructs speaking the Tele-MANAS helpline (`14416`) clearly and compassionately. |
| **Commercial Brand Steering** | Prompt instructs rejecting private chemical pesticide brands and using generic active ingredients, with KVK escalation. |
| **PII & Financial Security** | Prompt instructs warning the farmer not to share Aadhaar/OTP/bank details. No code-level redaction yet — do not treat this as a guarantee. |
| **Profile Memory Consent** | Prompt requires explicit verbal farmer consent (*"मी ही माहिती पुढच्या वेळसाठी लक्षात ठेवू का?"*) before saving crop or farm acreage facts. |
| **Market Exploitation** | Compares local trader bids against official Government MSP rates (2025-26: ₹7,710/qtl medium-staple cotton) and guides farmers to CCI procurement centers. |

---

## Known Limitations

- **Mandi prices are a static snapshot** (dated in `backend/src/mandi_prices.json`), not live market data. MSP values are the official 2025-26 rates. Live Agmarknet ingestion is future work.
- **Pest advisories are a 4-entry local dataset** with keyword matching and no cited sources. Verify any chemical advice with KVK before use; this is not an official government advisory service.
- **Guardrails are prompt-only.** There is no deterministic distress/PII filter, and consent is an LLM-supplied flag. Escalation creates a database ticket; nobody is automatically notified yet.
- **Latency numbers are still a budget.** Measurement is wired (`backend/src/latency.py`, p50/p95 logged per call), but no measured p50/p95 from a real call has been published yet.
- **No authentication** on the frontend token/analytics endpoints, and the analytics route shells out to a local Python script — do not deploy publicly as-is.
- **Telephony needs your own SIP trunk/carrier**; trunk and dispatch templates are included, but no live phone number is provided.
- The three agent entrypoints (web, SIP inbound, outbound) duplicate most tool code; a shared core is future work.

---

## License

This project is licensed under the [MIT License](LICENSE).
