# 🤖 J.A.R.V.I.S. — Assistente Pessoal de Desktop com IA

Assistente pessoal modular desenvolvido em **Python**, inspirado no J.A.R.V.I.S., projetado para operar com **custo zero**, baixo consumo de recursos locais e **controle estrito de permissões** sobre o sistema operacional e dispositivos residenciais.

---

## 🎯 Objetivo do Projeto

Construir um assistente de voz, texto, acesso remoto e automação residencial fluido, dotado de personalidade própria e capaz de interagir com o computador do usuário, com a web e com a casa inteligente (telemetria de hardware, monitoramento autônomo, pesquisas na internet em tempo real, abertura de aplicativos autorizados e controle de dispositivos IoT) sem expor o sistema a execuções arbitrárias de comandos.

### Pilares da Arquitetura

* **Custo Zero (100% Gratuito):** Utiliza tiers gratuitos de APIs de inferência em nuvem combinados com processamento local leve de áudio, busca web gratuita, rede privada Tailscale / WireGuard e automação local via Home Assistant/MQTT.
* **Arquitetura Híbrida (Low-RAM Footprint):** O raciocínio pesado é delegado para LLMs via API, enquanto a transcrição de voz roda localmente em CPU (`Faster-Whisper INT8` em memória), mantendo a GPU local livre e o consumo de RAM abaixo de 600 MB (ou ~45 MB no servidor headless FastAPI).
* **Alta Disponibilidade Multi-Provider & Baixa Latência:** Comunicação protegida por *Retry com Exponential Backoff*, `thinking_budget=0` no Gemini Flash, *circuit breaker* com *cooldown* para cota diária (`PerDay`), janela deslizante de histórico (*Sliding Window*), recuperação de *tool calls* malformadas e alternância automática entre provedores (`Google Gemini` → `Groq`).
* **Segurança por Design (Whitelists, Timed Approval, Anti-SSRF & Bearer Auth):** O modelo de linguagem **nunca** possui acesso direto ao terminal (`CMD`/`Bash`). Toda ação local passa por validação explícita (`config/permissions.json` + `sqlite3` com TTL) via `shell=False`, dispositivos residenciais obedecem estritamente a `config/home_map.yaml`, consultas web bloqueiam endereços locais/privados e a API remota exige autenticação por *Bearer Token*.
* **Observabilidade, Self-Health & Áudio Calibrado:** Rastreamentos técnicos são isolados em log rotativo único (`logs/jarvis.log`), o assistente monitora sua própria saúde operacional, executa coletas de telemetria em segundo plano e aplica pós-processamento acústico em memória via FFmpeg com *fallback* resiliente.

---

## 🧠 Arquitetura e Fluxo de Execução

```text
[Entrada Local: Voz / Texto]          [Entrada Remota: Mobile PWA via Tailscale / WireGuard]
            │                                            │
            ▼                                            ▼
[1. STT Local (Faster-Whisper RAM)]        [API FastAPI + Bearer Token Auth]
            │                                            │
            └─────────────────────┬──────────────────────┘
                                  ▼
[2. Cérebro Low-Latency (Gemini [budget=0] ──(Cooldown / Fallback)──► Groq + Sliding Window)]
          │                                                               │
          ├──► (Apenas diálogo) ──────────────────────────────────────────┼──► [logs/jarvis.log + Latency Metrics]
          │                                                               │
          └──► (Intenção de ação via Function Calling)
                    │
                    ▼
          [3. Camada de Segurança (Whitelists / Timed Approval / Anti-SSRF)]
                    │
                    ▼
          [4. Execução Isolada (Desktop, Monitor, Web & Smart Home)]
                    │
                    ▼
          [Retorno estruturado para o LLM] ───────────────────────────────┐
                                                                          ▼
                                               [5. Resposta (TTS Neural + FFmpeg ou JSON/PWA)]
```

---

## 🛠️ Stack Tecnológica

| Camada | Tecnologia | Papel no Sistema |
| :--- | :--- | :--- |
| **Linguagem** | Python 3.12 | Orquestração geral, assincronismo e integração com o SO. |
| **Cérebro (LLM)** | Google Gemini (`gemini-3.8-flash`, `thinking_budget=0`) + Groq | Processamento de linguagem natural de baixa latência, *circuit breaker* de cota e failover dinâmico. |
| **Ouvidos (STT)** | Faster-Whisper (`int8`) + `sounddevice` + `numpy` | Captura de microfone e transcrição local em CPU direto da RAM (*Zero-Disk I/O*) com filtro VAD. |
| **Voz (TTS)** | Edge-TTS + `FFmpeg` (Pipe DSP) + `pygame` | Síntese neural em português, equalização acústica em memória, *retry* com prosódia neutra e `--audition`. |
| **API & Acesso Remoto** | `FastAPI`, `Uvicorn`, `Tailscale / WireGuard`, PWA (HTML/JS puro) | Servidor desacoplado, autenticação Bearer, fila remota de aprovação e interface mobile instalável. |
| **Casa Inteligente (IoT)** | `Home Assistant` REST API (`urllib`) + `MQTT` + PyYAML | Controle e leitura de dispositivos mapeados em whitelist declarativa (`config/home_map.yaml`). |
| **Telemetria & Segurança** | `psutil`, `threading`, `subprocess`, `sqlite3` | Telemetria instantânea, daemon de monitoramento em background, *self-health* e launcher seguro. |
| **Conectividade Web** | `ddgs`, `urllib.request`, `html.parser` | Pesquisa em tempo real na internet e leitura limpa de páginas com limite de buffer e proteção anti-SSRF. |
| **Observabilidade & Config** | `logging` (RotatingFileHandler), `python-dotenv`, `PyYAML`, JSON | Isolamento de logs técnicos, métricas de latência, credenciais, personalidade e regras de permissão. |

---

## 🔒 Modelo de Segurança

Para mitigar riscos de execução indevida por alucinação do modelo, o assistente opera sob o princípio do **menor privilégio**:

1. O LLM recebe apenas as assinaturas das ferramentas registradas em `src/tools/registry.py` (com sanitização automática de argumentos vazios antes da execução).
2. Quando o usuário solicita uma ação (ex.: *"Abrir a calculadora"*, *"Abrir o WhatsApp"* ou *"Ligar a luz do quarto"*), o modelo retorna apenas uma intenção estruturada em JSON.
3. O módulo `app_launcher.py` valida se o alvo existe dentro de `config/permissions.json` e invoca o binário resolvido sem interpretador de shell (`shell=False`).
4. Para executáveis e aplicativos UWP/Microsoft Store fora da whitelist estática, uma *denylist* fixa bloqueia shells, interpretadores, WSL e binários críticos do sistema; aplicativos comuns liberam fluxo de **Timed Approval** persistido em `sqlite3` (`data/jarvis_security.db`) com TTL configurável (`TIMED_APPROVAL_TTL_MINUTES`), exigindo sempre confirmação explícita do usuário (via terminal local ou fila remota `/api/approvals` no PWA) fora do controle do LLM.
5. Nas ferramentas de internet (`src/tools/web_tools.py`), URLs passam por validação estrita de esquema (`http://` / `https://`) e resolução DNS antes e depois de redirecionamentos, bloqueando acessos a `localhost`, faixas privadas RFC 1918, link-local e metadados internos (proteção SSRF), além de limitar downloads a 256 KB em memória.
6. No servidor remoto (`src/api/server.py`), todos os endpoints `/api/*` exigem cabeçalho `Authorization: Bearer <JARVIS_API_TOKEN>` validado em tempo constante (`hmac.compare_digest`), operando preferencialmente sobre a interface privada criptografada do Tailscale / WireGuard.
7. Na automação residencial (`src/tools/smart_home.py`), apenas identificadores e ações explicitamente declarados em `config/home_map.yaml` sobre domínios seguros (`light`, `switch`, `fan`, `climate`, `cover`, `sensor`, `binary_sensor`, `scene`, `script`) são executados.

---

## 📁 Estrutura do Repositório

```text
Jarvis/
├── .env.example             # Modelo das variáveis de ambiente necessárias
├── .gitignore               # Bloqueio de credenciais (.env), logs/, data/, venv e temporários
├── requirements.txt         # Dependências fixadas de produção do projeto
├── requirements-dev.txt     # Dependências de desenvolvimento e testes (pytest)
├── pytest.ini               # Configuração da suíte de testes automatizados
├── README.md                # Documentação técnica e guia de instalação
├── docs/
│   └── TROUBLESHOOTING.md   # Diário de incidentes, causa raiz e resoluções técnicas
├── config/
│   ├── permissions.json     # Whitelist de aplicativos e diretórios permitidos
│   ├── personality.yaml     # Diretrizes de tom, comportamento e identidade do assistente
│   └── home_map.yaml        # Whitelist declarativa de cômodos, dispositivos e ações IoT
├── tests/                   # Suíte automatizada de testes unitários (87 testes via pytest)
└── src/
    ├── __init__.py
    ├── main.py              # Loop principal híbrido local (voz + texto) e orquestração CLI
    ├── api/
    │   ├── __init__.py
    │   ├── server.py        # Servidor FastAPI desacoplado, Bearer auth e fila remota de aprovação
    │   └── static/
    │       ├── index.html   # Interface mobile PWA responsiva (chat, voz e aprovações)
    │       ├── manifest.json # Manifesto PWA para instalação na tela inicial
    │       └── sw.js        # Service Worker leve para registro do PWA
    ├── brain/
    │   ├── llm_client.py    # Adaptador Gemini/Groq low-latency, cooldown de cota, failover e tool calling
    │   └── prompt.py        # Carregamento dinâmico da personalidade
    ├── utils/
    │   ├── __init__.py
    │   ├── logger.py        # Logger rotativo único seguro para Windows (logs/jarvis.log)
    │   └── metrics.py       # Rastreador de latência, uptime e failovers do assistente
    ├── voice/
    │   ├── __init__.py
    │   ├── listener.py      # Captura de microfone e transcrição STT em RAM (Faster-Whisper)
    │   └── speaker.py       # Síntese TTS resiliente, filtro acústico FFmpeg em memória e --audition
    └── tools/
        ├── __init__.py
        ├── registry.py      # Definição, sanitização de args e despacho seguro das ferramentas
        ├── system_info.py   # Leitura instantânea de telemetria de hardware (CPU, RAM, Disco)
        ├── monitor.py       # Daemon de monitoramento contínuo em background e self-health
        ├── security_store.py # Persistência SQLite de permissões temporárias (Timed Approval)
        ├── app_launcher.py  # Executor controlado por whitelist, denylist fixa, UWP e Timed Approval
        ├── web_tools.py     # Pesquisa web em tempo real e leitura limpa de páginas com anti-SSRF
        └── smart_home.py    # Integração residencial whitelist-only via Home Assistant REST & MQTT
```

---

## 🚀 Como Executar Localmente

### 1. Pré-requisitos

* **Python 3.11+** instalado e adicionado ao `PATH`.
* **FFmpeg** instalado no sistema operacional (necessário para manipulação e filtragem de áudio).
* Microfone e saída de áudio ativos (para o modo voz local).
* Uma chave de API gratuita do [Google AI Studio](https://aistudio.google.com/) e/ou [Groq Cloud](https://console.groq.com/).

### 2. Instalação

```bash
# Clone o repositório
git clone [https://github.com/exppedito/Jarvis.git](https://github.com/exppedito/Jarvis.git)
cd Jarvis

# Crie e ative o ambiente virtual
python -m venv venv
source venv/Scripts/activate  # No Linux/macOS: source venv/bin/activate

# Instale as dependências
pip install -r requirements.txt
```

### 3. Configuração das Variáveis de Ambiente

Copie o arquivo de exemplo e insira suas chaves de API:

```bash
cp .env.example .env
```

Edite o arquivo `.env` com suas credenciais:

```env
LLM_PROVIDER=gemini
GEMINI_API_KEY=sua_chave_aqui
GROQ_API_KEY=sua_chave_opcional_de_fallback_aqui
TTS_VOICE=pt-BR-AntonioNeural
TTS_RATE=-8%
TTS_PITCH=-13Hz
TTS_TIMBRE=jarvis
WHISPER_MODEL=base
TIMED_APPROVAL_TTL_MINUTES=30
JARVIS_API_TOKEN=gere_um_token_secreto_aqui
JARVIS_API_HOST=127.0.0.1
JARVIS_API_PORT=8000
HA_URL=[http://homeassistant.local:8123](http://homeassistant.local:8123)
HA_TOKEN=seu_token_longa_duracao_ha_aqui
MQTT_BROKER=
MQTT_PORT=1883
```

### 4. Execução

```bash
# Iniciar o assistente local (modo voz ou texto)
python -m src.main

# Iniciar o servidor API + PWA para acesso remoto (ex.: via Tailscale / WireGuard)
python -m src.api.server

# Testar e comparar perfis vocais no terminal
python -m src.voice.speaker --audition

# Executar a suíte de testes automatizados (87 testes unitários)
python -m pytest
```

---

## 🗺️ Roadmap de Desenvolvimento

* [x] **Fase 1:** Estruturação modular do repositório, isolamento de ambiente e segurança de credenciais.
* [x] **Fase 2:** Implementação do núcleo conversacional (`brain`) com personalidade customizável, memória de sessão, retry exponencial e diário de troubleshooting.
* [x] **Fase 3:** Criação das ferramentas de telemetria de hardware (`psutil`), executor controlado via `permissions.json` (`shell=False`), failover dinâmico (`Gemini -> Groq`) e loop agêntico de *Function Calling*.
* [x] **Fase 4:** Integração da pipeline de áudio bidirecional (STT local em RAM com Faster-Whisper + TTS neural com Edge-TTS) em modo híbrido voz/texto.
* [x] **Side-Task 01:** Isolamento de stack traces em log rotativo (`logs/jarvis.log`) e sanitização de mensagens de erro na interface.
* [x] **Side-Task 02:** Monitoramento autônomo em segundo plano (picos, quedas e processos ofensores) e telemetria interna (*self-health*) do assistente.
* [x] **Side-Task 03:** Otimização de latência (`thinking_budget=0`, janela deslizante de histórico, teto de tokens e telemetria de tempo de resposta).
* [x] **Side-Task 04:** Calibração acústica provisória via FFmpeg (`TTS_TIMBRE=jarvis`) e CLI de audição comparativa (`--audition`).
* [x] **Pré-v2.0 (Higiene & Base de Testes):** Unificação de schemas de ferramentas, validação estrita de esquema URI e suíte automatizada (`pytest`).
* [x] **v2.0 — Pilar 1:** Permissões dinâmicas com consentimento temporário (*Timed Approval* via `sqlite3`, suporte UWP/Store e *denylist* fixa).
* [x] **v2.0 — Pilar 2:** Conectividade web em tempo real e leitura limpa de páginas a custo zero (`src/tools/web_tools.py`).
* [x] **v2.0 — Pilar 3:** API desacoplada (`FastAPI`) + acesso remoto criptografado (`Tailscale / WireGuard` + `PWA`).
* [x] **v2.0 — Pilar 4:** Integração residencial (`Home Assistant` & `MQTT` em `src/tools/smart_home.py`).

---

## 📚 Documentação Complementar

* [Diário de Engenharia & Troubleshooting](docs/TROUBLESHOOTING.md) — Registro detalhado dos desafios técnicos enfrentados durante a construção e suas respectivas soluções.
