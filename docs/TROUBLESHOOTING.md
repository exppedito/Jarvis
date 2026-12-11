# 🛠️ Troubleshooting & Diário de Engenharia

Registro cronológico dos incidentes técnicos encontrados durante o desenvolvimento do J.A.R.V.I.S., detalhando o diagnóstico de causa raiz, a resolução aplicada e a justificativa arquitetural de cada solução.

---

## Incidente 01 — Encerramento Prematuro do Cliente HTTP (`Cannot send a request, as the client has been closed`)

* **O Problema:** Ao iniciar o módulo conversacional (`python -m src.main`) e enviar a primeira mensagem, o assistente falhava ao tentar se comunicar com a API do Gemini, retornando a exceção `Cannot send a request, as the client has been closed`.
* **Por que aconteceu (Causa Raiz):** Na implementação inicial de `JarvisBrain._initialize_provider()`, o objeto `genai.Client(api_key=api_key)` foi atribuído a uma variável local (`client`). Assim que o método de inicialização concluía sua execução, o *Garbage Collector* do Python detectava que não havia referências ativas ao objeto, desalocava-o da memória e encerrava o pool de conexões HTTP subjacente (`httpx`). Quando `send_message()` era invocado posteriormente no loop principal, o canal de transporte já estava fechado.
* **Como foi sanado:** Promovemos a instância do cliente para um atributo da própria classe (`self.gemini_client = genai.Client(...)`) e implementamos o método `close()` chamado no bloco `finally` do `main.py`.
* **Validação e Justificativa Técnica:** Após a alteração, o erro de conexão fechada foi eliminado e o terminal passou a encerrar o processo sem travar o shell. Manter o cliente vinculado ao ciclo de vida da instância `JarvisBrain` reaproveita o pool de conexões TCP/TLS durante toda a sessão (reduzindo a latência entre perguntas) e garante liberação limpa de recursos ao sair.

---

## Incidente 02 — Modelo Descontinuado na API (`404 NOT_FOUND: models/gemini-2.5-flash`)

* **O Problema:** Após estabilizar a conexão HTTP, a primeira requisição real ao endpoint retornou erro HTTP `404 NOT_FOUND`, informando que `models/gemini-2.5-flash` não está mais disponível para novos usuários e recomendando a migração para `models/gemini-3.8-flash`.
* **Por que aconteceu (Causa Raiz):** O identificador do modelo estava fixo (*hardcoded*) no código-fonte apontando para uma geração anterior que sofreu *deprecation* no Google AI Studio para chaves recém-criadas.
* **Como foi sanado:** Atualizamos o modelo padrão para `gemini-3.8-flash` e desacoplamos sua definição através da leitura de variável de ambiente (`os.getenv("GEMINI_MODEL", "gemini-3.8-flash")`).
* **Validação e Justificativa Técnica:** Ao executar `python -m src.main`, o J.A.R.V.I.S. estabeleceu a sessão com sucesso e respondeu respeitando as diretrizes de personalidade sem Markdown. Externalizar o identificador do modelo para variáveis de ambiente segue o princípio de configuração desacoplada (*Twelve-Factor App*), permitindo futuras atualizações de versão sem alteração no código-fonte.

---

## Incidente 03 — Instabilidade Transitória em Picos de Demanda (`503 UNAVAILABLE`)

* **O Problema:** Durante diálogos sequenciais no terminal, a primeira pergunta era respondida normalmente, mas perguntas subsequentes falhavam intermitentemente com erro HTTP `503 UNAVAILABLE` (*"This model is currently experiencing high demand"*), expondo um dicionário JSON bruto na saída do assistente.
* **Por que aconteceu (Causa Raiz):** Endpoints gratuitos de inferência em nuvem sofrem oscilações momentâneas de capacidade. O cliente HTTP executava apenas uma tentativa síncrona sem mecanismo de tolerância a falhas transitórias, além de acoplar o histórico dentro de um objeto de sessão opaco.
* **Como foi sanado:** Implementamos o padrão **Retry com Exponential Backoff** (`_call_with_retry`, com até 3 tentativas e intervalos crescentes de `1.5s` e `3.0s` para códigos `503` e `429`), desacoplamos o histórico de mensagens em uma lista explícita (`self.gemini_history`) com *rollback* (`pop()`) em caso de falha e substituímos exceções brutas por respostas alinhadas à personalidade do assistente.
* **Validação e Justificativa Técnica:** Nos testes em sequência, o J.A.R.V.I.S. manteve a continuidade do diálogo e a memória contextual mesmo sob oscilações da API. Essa é a abordagem padrão em sistemas distribuídos porque absorve micro-indisponibilidades sem intervenção do usuário, preserva a integridade da alternância `user/model` no histórico e impede vazamento de stack traces na interface de voz.

---

## Incidente 04 — Esgotamento da Cota Diária Gratuita (`429 RESOURCE_EXHAUSTED`) e Bloqueio de Retorno da Whitelist

* **O Problema:** Ao solicitar a abertura de um programa não autorizado (*"Abra o editor de registros do windows"*), o assistente não acionava a camada de permissão nem informava os aplicativos permitidos, retornando erro `429 RESOURCE_EXHAUSTED` (`limit: 20` requisições/dia no tier gratuito do `gemini-3.8-flash`).
* **Por que aconteceu (Causa Raiz):** O teto diário de 20 requisições gratuitas do provedor primário havia sido atingido, fazendo a API recusar a requisição antes mesmo da etapa de *Function Calling*. Além disso, o mecanismo de retentativas insistia em erros `429` marcados com `PerDay` (que não se resolvem em segundos), e o núcleo operava sem failover automático entre provedores.
* **Como foi sanado:** Evoluímos `JarvisBrain` (`src/brain/llm_client.py`) para uma arquitetura **Multi-Provider com Failover Automático (`Gemini -> Groq`)**, interrompendo retentativas imediatas quando o erro contém `PerDay`, implementando suporte completo a *Tool Calling* no adaptador do Groq (`GROQ_TOOLS_SCHEMA`) e enriquecendo o retorno de `status: "denied"` em `src/tools/app_launcher.py` e `config/personality.yaml` para listar explicitamente os itens autorizados.
* **Validação e Justificativa Técnica:** O failover transparente entre provedores gratuitos garante continuidade operacional a custo zero: quando a cota diária do provedor primário se esgota, o assistente transfere a inferência e a execução de ferramentas para o provedor secundário sem interrupção para o usuário.

---

## Incidente 05 — Modelo Descontinuado no Provedor de Contingência (`404 model_not_found: llama-3.3-70b-versatile`)

* **O Problema:** Ao acionar o fallback automático para o Groq, a chamada falhou com erro HTTP `404` (`The model llama-3.3-70b-versatile does not exist or you do not have access to it`).
* **Por que aconteceu (Causa Raiz):** O identificador do modelo secundário estava fixo (*hardcoded*) no código-fonte, tornando o caminho de contingência vulnerável ao ciclo de descontinuação de modelos da API do Groq.
* **Como foi sanado:** Implementamos o método `_resolve_groq_model()` em `JarvisBrain`, que consulta dinamicamente o endpoint `groq_client.models.list()` na inicialização, descarta modelos especializados não conversacionais (`whisper`, `tts`, `guard`, `embed`) e seleciona automaticamente o modelo ativo prioritário disponível na conta (ou respeita `GROQ_MODEL` no `.env`).
* **Validação e Justificativa Técnica:** No teste de validação (`python -m src.main`), ao solicitar *"Abra o editor de registros do windows"*, o sistema detectou o limite de cota do Gemini, alternou automaticamente para o modelo ativo `qwen/qwen3.8-27b` no Groq, executou `open_application({"app_name": "regedit"})`, bloqueou o acesso via whitelist e respondeu em linguagem natural listando todos os 7 aplicativos e links autorizados. A descoberta dinâmica de modelos elimina manutenção manual por *deprecation* e assegura resiliência real no failover.

---

## Incidente 06 — Incompatibilidade de Assinatura na Decodificação de Áudio (`TypeError: open() got an unexpected keyword argument 'metadata_errors'`)

* **O Problema:** Na primeira execução do modo de voz (`src/voice/listener.py`), o sintetizador de saída (`Edge-TTS`) funcionou normalmente, mas a captura do microfone falhava na etapa de transcrição com `[ERRO STT]: Falha na transcrição (open() got an unexpected keyword argument 'metadata_errors')`.
* **Por que aconteceu (Causa Raiz):** Ao passar o caminho de um arquivo `.wav` em disco para `WhisperModel.transcribe(tmp_path)`, o `faster-whisper` invoca internamente a biblioteca `PyAV` (`av.open(..., metadata_errors="ignore")`). Versões recentes do `PyAV` no Python 3.12 removeram o argumento `metadata_errors` da assinatura de `av.open()`, quebrando a leitura de arquivos de áudio intermediários.
* **Como foi sanado:** Eliminamos o uso de arquivos `.wav` temporários e convertemos os frames capturados pelo `sounddevice` (`int16`) diretamente em um vetor NumPy 1D `float32` normalizado (`[-1.0, 1.0]`) na memória RAM, passando o array diretamente para `self.model.transcribe(audio_float32, ...)` com verificação prévia de nível RMS.
* **Validação e Justificativa Técnica:** Nos testes subsequentes, o `faster-whisper` transcreveu a fala em português instantaneamente (`Você (voz): ...`). Processar o áudio 100% em RAM (*Zero-Disk I/O*) não apenas contorna a dependência do decodificador externo `PyAV`, como também reduz a latência de transcrição e evita operações desnecessárias de escrita/exclusão no SSD.

---

## Incidente 07 — Failover Não Acionado em Sobrecarga (`503 UNAVAILABLE`) do Provedor Primário

* **O Problema:** Após validar a transcrição de voz no Incidente 06, a requisição falada ao Gemini sofreu sobrecarga (`503 UNAVAILABLE`) e o assistente respondeu que os servidores neurais estavam sobrecarregados em vez de alternar para o Groq.
* **Por que aconteceu (Causa Raiz):** O bloco de contingência em `JarvisBrain.think()` verificava apenas códigos de esgotamento de cota (`429` / `RESOURCE_EXHAUSTED`), não incluindo códigos de indisponibilidade/sobrecarga (`503` / `UNAVAILABLE`) como gatilho de failover.
* **Como foi sanado:** Expandimos a verificação `should_fallback` em `src/brain/llm_client.py` para acionar o provedor secundário (`Groq`) tanto em erros `429`/`RESOURCE_EXHAUSTED` quanto em erros `503`/`UNAVAILABLE` após as retentativas locais.
* **Validação e Justificativa Técnica:** Nos testes ponta a ponta por voz, quando o provedor primário apresentou sobrecarga, o sistema comutou automaticamente para o Groq, executou as ferramentas solicitadas e sintetizou a resposta em áudio sem interrupção. Tratar tanto erros de cota quanto de disponibilidade garante resiliência real em arquiteturas multi-provider.

---

## Incidente 08 — Corrupção de Colagem Multi-Linha no Git Bash (`bash: [200~cat: command not found`)

* **O Problema:** Ao colar um bloco extenso de código via *heredoc* (`cat << 'EOF' > src/brain/llm_client.py`) no terminal Git Bash do VS Code, o shell retornou `bash: [200~cat: command not found` e truncou o arquivo de destino.
* **Por que aconteceu (Causa Raiz):** O recurso *Bracketed Paste Mode* do terminal envolve blocos colados com as sequências de escape ANSI `\e[200~` (início) e `\e[201~` (fim). Sob colagens grandes de múltiplas linhas no ConPTY do Windows, o buffer descartou o byte `ESC` (`\e`) inicial, injetando `[200~` literalmente antes do comando `cat`.
* **Como foi sanado:** Desativamos o *Bracketed Paste* na sessão do shell (`bind 'set enable-bracketed-paste off'`) antes de reescrever o arquivo via *heredoc*.
* **Validação e Justificativa Técnica:** Após desabilitar a sequência de controle de colagem, `src/brain/llm_client.py` foi gravado integralmente, validado em execução com `python -m src.main` e comprovado pela gravação limpa de eventos, retries e failovers em `logs/jarvis.log`.

---

## Incidente 09 — Módulo Não Encontrado na Importação (`ModuleNotFoundError: No module named 'src.tools.monitor'`)

* **O Problema:** Ao iniciar o assistente (`python -m src.main`) após atualizar `src/tools/registry.py`, a execução falhou imediatamente com `ModuleNotFoundError: No module named 'src.tools.monitor'`.
* **Por que aconteceu (Causa Raiz):** Durante a criação em lote dos arquivos da Side-Task 02 no terminal Git Bash, o bloco *heredoc* de `src/tools/monitor.py` foi descartado na colagem multi-linha, deixando `registry.py` apontando para um módulo inexistente no disco.
* **Como foi sanado:** Reativamos o ambiente virtual (`source venv/Scripts/activate`), desabilitamos o *Bracketed Paste* (`bind 'set enable-bracketed-paste off'`), gravamos `src/tools/monitor.py` integralmente e validamos sua existência com `ls -lh`.
* **Validação e Justificativa Técnica:** Nos testes em seguida, o J.A.R.V.I.S. iniciou uma coleta autônoma de 1 minuto (12 amostras a cada 5s) em *daemon thread*, respondeu perguntas em paralelo sem bloqueio e consolidou o relatório completo de picos, médias e processos ofensores.

## Incidente 10 — `PermissionError: [WinError 32]` na rotação de `logs/jarvis.log` no Windows
- **Sintoma:** Ao atingir 1 MB em `logs/jarvis.log`, o console exibia repetidamente `--- Logging error ---` seguido de `PermissionError: [WinError 32] O arquivo já está sendo usado por outro processo` durante chamadas `logger.info()`.
- **Causa Raiz:** A função `get_logger(name)` instanciava um `RotatingFileHandler` independente para cada sub-logger (`jarvis.brain`, `jarvis.voice.speaker`, `jarvis.tools.monitor`), mantendo múltiplos *file handles* abertos simultaneamente no mesmo arquivo. No Windows, `os.rename()` falha quando outro handle do próprio processo ainda mantém o arquivo aberto.
- **Solução Aplicada:** Centralizado um único `_WindowsSafeRotatingFileHandler` no logger raiz `"jarvis"` em `src/utils/logger.py` com propagação (`propagate = True`) para os sub-loggers e tratamento resiliente de `PermissionError` durante `doRollover()`.
---

## Incidente 11 — Latência por Cota Diária (`429 PerDay`), `tool_use_failed` no Groq e Chaves Vazias em Ferramentas

- **O Problema:** Após atingir o limite diário gratuito de 20 requisições/dia do `gemini-3.8-flash`, o assistente continuava tentando chamar o Gemini em todos os turnos seguintes antes de acionar o fallback, adicionando latência desnecessária. Além disso, no provedor secundário Groq, modelos Qwen/GPT-OSS falhavam ocasionalmente com `400 BadRequestError (tool_use_failed)` ou enviavam dicionários com chave vazia (`{"": {}}`) em funções sem argumentos.
- **Por que aconteceu (Causa Raiz):** O `JarvisBrain` não mantinha estado de *cooldown* em memória quando recebia `GenerateRequestsPerDay`, a descoberta automática de modelos do Groq priorizava `qwen/` sem retentativa para XML malformado de ferramenta, e `execute_tool()` repassava chaves vazias diretamente via `**kwargs`.
- **Como foi sanado:** Implementado *circuit breaker* temporal (`gemini_cooldown_until`: 3600s para `PerDay` e 30s para falhas transitórias `429/503`), priorização de `llama-3.3` no Groq com *retry* rápido para `tool_use_failed` em `src/brain/llm_client.py`, e sanitização de chaves vazias em `src/tools/registry.py`.
- **Validação e Justificativa Técnica:** Confirmado em `logs/jarvis.log` e na suíte automatizada (`pytest`): após o primeiro `429 PerDay`, os turnos seguintes roteiam diretamente para o Groq sem desperdício de rede e ferramentas zero-arg executam na primeira tentativa.

---

## Incidente 12 — Oscilação Transitória do `edge-tts` (`NoAudioReceived`) e Persistência Compartilhada nos Testes da API Remota

- **O Problema:** Oscilações pontuais no endpoint WebSocket do `edge-tts` geravam `edge_tts.exceptions.NoAudioReceived` sem nova tentativa, deixando o turno sem resposta falada. Na validação da fila remota de *Timed Approval* da API FastAPI (`tests/test_api_server.py`), execuções subsequentes reaproveitavam a permissão gravada no banco real `data/jarvis_security.db`, pulando a criação do item pendente.
- **Por que aconteceu (Causa Raiz):** `JarvisSpeaker.speak()` realizava uma única tentativa assíncrona com prosódia customizada (`rate=-8%`, `pitch=-13Hz`), e o teste de integração da API não isolava o caminho do banco SQLite em diretório temporário (`tmp_path`).
- **Como foi sanado:** Criado `_synthesize_with_resilience()` em `src/voice/speaker.py` (duas tentativas com timbre calibrado seguidas de *fallback* neutro `+0%`/`+0Hz`) e isolado o banco SQLite via `tmp_path` nos testes da API remota.
- **Validação e Justificativa Técnica:** A síntese vocal recuperou-se automaticamente de falhas simuladas e reais do serviço TTS, e toda a suíte atingiu 81 testes unitários aprovados.

---

## Incidente 13 — Incompatibilidade do Tailscale no iOS 15 (iPhone 7 Plus), Interface VirtualBox e DNS no WireGuard

- **O Problema:** Ao tentar parear o cliente mobile (iPhone 7 Plus) com o servidor FastAPI do J.A.R.V.I.S. na porta `8000`, o aplicativo oficial do Tailscale não pôde ser instalado por exigir iOS 16.0 ou superior. Na migração alternativa para o **WireGuard**, o túnel conectava sem tráfego útil devido ao apontamento para um adaptador de rede virtual do VirtualBox e falha de resolução DNS no iOS.
- **Por que aconteceu (Causa Raiz):** Dispositivos Apple limitados ao iOS 15 não suportam versões atuais do cliente Tailscale. Além disso, o `ipconfig` do Windows 11 exibia múltiplas interfaces (`Ethernet 6` com `192.168.56.1` pertencente ao VirtualBox Host-Only Network e `Ethernet 5` com `192.168.0.10` na LAN física), e o cliente iOS do WireGuard exige servidor DNS explícito (`1.1.1.1`) na seção `[Interface]` para rotear consultas corretamente quando o túnel está ativo.
- **Como foi sanado:** Configuramos um túnel ponto a ponto **WireGuard** (`10.77.0.1/24` no host Windows e `10.77.0.2/32` no iPhone), apontando o `Endpoint` para o IPv4 real da rede local (`192.168.0.10:51820`), definindo `DNS = 1.1.1.1` no cliente iOS e vinculando o servidor FastAPI com `JARVIS_API_HOST=0.0.0.0`.
- **Validação e Justificativa Técnica:** O PWA mobile conectou em `http://10.77.0.1:8000`, validou a autenticação Bearer com indicador verde em `/api/health` e executou tanto diálogos com o LLM quanto pesquisas web em tempo real pelo navegador do celular.

---

## Incidente 14 — Alta Latência no Provedor Gemini (~33s) e Erro HTTP 422 em Payloads Longos

- **O Problema:** As respostas via `/api/chat` utilizando o Gemini como provedor primário apresentavam latência elevada (~33,7 segundos por turno), enquanto o envio de blocos extensos de código pelo PWA mobile (como scripts VBA de ~11.600 caracteres) falhava imediatamente com `Erro (422): [object Object]`.
- **Por que aconteceu (Causa Raiz):** O `JarvisBrain` operava apenas com failover unidirecional (`Gemini -> Groq`) e executava até 3 retentativas síncronas com *backoff* exponencial antes de acionar o provedor secundário. Além disso, o schema Pydantic `ChatRequest` limitava `message` a `max_length=4000` caracteres, e o JavaScript do PWA exibia `data.detail` diretamente sem tratar o formato em lista (`[{"msg": ...}]`) retornado pelo FastAPI em erros de validação `422`.
- **Como foi sanado:**
  1. Implementado failover bidirecional (`groq <-> gemini` e modo `auto`) em `src/brain/llm_client.py`, reduzindo retentativas para `1` quando há provedor secundário ativo, enxugando a janela deslizante para `8` mensagens e priorizando `groq` com fallback para `gemini-2.5-flash-lite`.
  2. Ampliado o limite de `ChatRequest.message` para `25000` caracteres em `src/api/server.py` (com validação de tipo `str` para `last_provider`) e ajustado o tratamento de erros JSON em `src/api/static/index.html` para formatar listas de `detail`.
- **Validação e Justificativa Técnica:** Todos os 87 testes unitários passaram (`pytest`), a latência das respostas caiu para a faixa sub-segundo no Groq e o PWA passou a aceitar e exibir mensagens de validação de forma legível para scripts longos.

---

## Incidente 14 — Alta Latência no Provedor Gemini (~33s) e Erro HTTP 422 em Payloads Longos

- **O Problema:** As respostas via `/api/chat` utilizando o Gemini como provedor primário apresentavam latência elevada (~33,7 segundos por turno), enquanto o envio de blocos extensos de código pelo PWA mobile (como scripts VBA de ~11.600 caracteres) falhava imediatamente com `Erro (422): [object Object]`.
- **Por que aconteceu (Causa Raiz):** O `JarvisBrain` operava apenas com failover unidirecional (`Gemini -> Groq`) e executava até 3 retentativas síncronas com *backoff* exponencial antes de acionar o provedor secundário. Além disso, o schema Pydantic `ChatRequest` limitava `message` a `max_length=4000` caracteres, e o JavaScript do PWA exibia `data.detail` diretamente sem tratar o formato em lista (`[{"msg": ...}]`) retornado pelo FastAPI em erros de validação `422`.
- **Como foi sanado:**
  1. Implementado failover bidirecional (`groq <-> gemini` e modo `auto`) em `src/brain/llm_client.py`, reduzindo retentativas para `1` quando há provedor secundário ativo, enxugando a janela deslizante para `8` mensagens e priorizando `groq` com fallback para `gemini-2.5-flash-lite`.
  2. Ampliado o limite de `ChatRequest.message` para `25000` caracteres em `src/api/server.py` (com validação de tipo `str` para `last_provider`) e ajustado o tratamento de erros JSON em `src/api/static/index.html` para formatar listas de `detail`.
- **Validação e Justificativa Técnica:** Todos os 87 testes unitários passaram (`pytest`), a latência das respostas caiu para a faixa sub-segundo no Groq e o PWA passou a aceitar e exibir mensagens de validação de forma legível para scripts longos.

---

## Incidente 14 — Alta Latência no Provedor Gemini (~33s) e Erro HTTP 422 em Payloads Longos

- **O Problema:** As respostas via `/api/chat` utilizando o Gemini como provedor primário apresentavam latência elevada (~33,7 segundos por turno), enquanto o envio de blocos extensos de código pelo PWA mobile (como scripts VBA de ~11.600 caracteres) falhava imediatamente com `Erro (422): [object Object]`.
- **Por que aconteceu (Causa Raiz):** O `JarvisBrain` operava apenas com failover unidirecional (`Gemini -> Groq`) e executava até 3 retentativas síncronas com *backoff* exponencial antes de acionar o provedor secundário. Além disso, o schema Pydantic `ChatRequest` limitava `message` a `max_length=4000` caracteres, e o JavaScript do PWA exibia `data.detail` diretamente sem tratar o formato em lista (`[{"msg": ...}]`) retornado pelo FastAPI em erros de validação `422`.
- **Como foi sanado:**
  1. Implementado failover bidirecional (`groq <-> gemini` e modo `auto`) em `src/brain/llm_client.py`, reduzindo retentativas para `1` quando há provedor secundário ativo, enxugando a janela deslizante para `8` mensagens e priorizando `groq` com fallback para `gemini-2.5-flash-lite`.
  2. Ampliado o limite de `ChatRequest.message` para `25000` caracteres em `src/api/server.py` (com validação de tipo `str` para `last_provider`) e ajustado o tratamento de erros JSON em `src/api/static/index.html` para formatar listas de `detail`.
- **Validação e Justificativa Técnica:** Todos os 87 testes unitários passaram (`pytest`), a latência das respostas caiu para a faixa sub-segundo no Groq e o PWA passou a aceitar e exibir mensagens de validação de forma legível para scripts longos.
