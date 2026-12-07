---
name: gerar-plano-testes
description: Gera plano de testes a partir de um ou mais tickets Jira (ex ST-123), cruzando ticket, comentários, histórico de bugs e o PR/MR vinculado (diff + discussão), e abre o QA Evidence Runner para executar e gerar o relatório em PDF no Jira. Use quando o usuário informar chaves de ticket ou pedir um plano de testes para uma task.
argument-hint: "<TICKET> [<TICKET> ...]"
---

# Skill: Gerar Plano de Testes & QA Evidence Runner

## Quando usar
Quando o usuário digitar um ou mais números de ticket Jira (ex: `PROJ-123`, `VIN-456`, ou `PROJ-123 PROJ-124` para tickets complementares da mesma funcionalidade — ex: front-end + back-end) ou pedir para gerar um plano de testes para uma task.

## O que fazer

### 1. Identificar o(s) ticket(s) Jira
O argumento (`args`) pode conter **um ou mais** números de ticket, separados por espaço e/ou vírgula (ex: `ST-100`, ou `ST-100 ST-101`, ou `ST-100, ST-101, ST-102`). Se o usuário não passou args, peça o(s) número(s) da(s) task(s).

Quando houver mais de um ticket, trate-os como **partes complementares da mesma entrega** (ex: um ticket de front-end e outro de back-end da mesma feature) — o objetivo final é **um único plano de testes consolidado**, não um plano por ticket.

### 2. Buscar cada ticket no Jira via API

Leia as credenciais do Jira a partir das variáveis de ambiente:
- `JIRA_BASE_URL` — ex: `https://suaempresa.atlassian.net`
- `JIRA_EMAIL` — ex: `usuario@empresa.com`
- `JIRA_API_TOKEN` — token de API gerado em id.atlassian.com

Para **cada** ticket informado, execute o comando Bash abaixo (substituindo `$TICKET_NUMBER`):

```bash
curl -s \
  -u "$JIRA_EMAIL:$JIRA_API_TOKEN" \
  -H "Content-Type: application/json" \
  "$JIRA_BASE_URL/rest/api/3/issue/$TICKET_NUMBER?expand=names" \
  | python3 -c "
import json, sys
d = json.load(sys.stdin)
if 'fields' not in d:
    print('ERRO:', d.get('errorMessages') or d); sys.exit()
names, f = d.get('names', {}), d['fields']
def txt(n):
    if isinstance(n, dict):
        if n.get('type') == 'text': return n.get('text', '')
        s = ''.join(txt(c) for c in n.get('content', []))
        return s + ('\n' if n.get('type') in ('paragraph', 'heading', 'listItem', 'tableRow', 'codeBlock') else '')
    if isinstance(n, list): return ''.join(txt(c) for c in n)
    return str(n)
def val(v):
    if isinstance(v, dict) and v.get('type') == 'doc': return txt(v).strip()
    if isinstance(v, str): return v.strip()
    if isinstance(v, (int, float)): return str(v)
    return None
print('KEY:', d['key']); print('ISSUE_ID:', d['id']); print('SUMMARY:', f.get('summary', ''))
print('ISSUE_TYPE:', (f.get('issuetype') or {}).get('name', ''))
print('STATUS:', (f.get('status') or {}).get('name', ''))
print('LABELS:', ','.join(f.get('labels', [])))
print('COMPONENTS:', ','.join(c.get('name', '') for c in f.get('components', [])))
p = f.get('parent')
if p: print('PARENT:', p['key'], '-', p['fields'].get('summary', ''))
for l in f.get('issuelinks', []):
    o = l.get('outwardIssue') or l.get('inwardIssue') or {}
    print('LINK:', (l.get('type') or {}).get('name', ''), o.get('key', ''), '-', (o.get('fields') or {}).get('summary', ''))
for s in f.get('subtasks', []): print('SUBTASK:', s['key'], '-', s['fields'].get('summary', ''))
for a in f.get('attachment', []): print('ATTACHMENT:', a['filename'], a['content'])
skip = {'summary', 'environment'}
for k, v in f.items():
    if k in skip or not (k == 'description' or k.startswith('customfield')): continue
    t = val(v)
    if t: print(f'\n### {names.get(k, k)}\n{t}')
for c in (f.get('comment') or {}).get('comments', []):
    print(f\"\n### COMENTÁRIO ({c['author']['displayName']}, {c['created'][:10]})\n{txt(c['body']).strip()}\")
"
```

O script lista **todos** os campos de texto preenchidos (Descrição, Objetivo, Solução proposta, Critérios de aceite, Especificação Técnica, Riscos, Impactos, Dependências...), além de ticket pai, links, subtarefas, anexos e comentários. Use **todo** esse conteúdo na análise: os critérios de aceite viram a base dos casos, e riscos/impactos/comentários (ex: bloqueios de teste) viram avisos no encerramento. Se houver anexos de imagem (diagramas), baixe-os com `curl -s -L -u "$JIRA_EMAIL:$JIRA_API_TOKEN" -o <arquivo> "<url do anexo>"` e leia o arquivo.

#### 2.1. Comentários do ticket (regras de negócio esclarecidas na discussão)

Leia **todos** os comentários (`### COMENTÁRIO`) com atenção: muitas regras de negócio, exceções e decisões de escopo só aparecem na discussão do card. Quando um comentário contradiz ou complementa a Descrição/Critérios de aceite, **o comentário mais recente prevalece**; registre a divergência no encerramento. Comentários que reportam bloqueios de teste (ex: ambiente quebrado, webhook não chega) viram aviso no encerramento, não caso de teste.

**Plano de testes já postado por alguém:** se algum comentário já contém um plano (marcadores como "Etapa de Testes", "Plano de testes", "Matriz de Testes"), compare a data dele com a dos comentários/commits do PR/MR (seção 2.3). Um plano aprovado **antes** de uma mudança colateral pode estar defasado sem que ninguém tenha percebido: avise isso explicitamente no encerramento (quem postou, quando, e o que mudou depois) em vez de ignorá-lo ou substituí-lo em silêncio.

#### 2.2. Histórico de bugs do mesmo componente (foco em regressão)

Para cada ticket, rode o script abaixo (`python3 - $TICKET_NUMBER`). Ele monta um JQL com os bugs anteriores do mesmo componente (ou, se o ticket não tiver componente, das mesmas `[tags]` do sumário, ex: `[banking-tax-invoice]`) e lista os mais recentes:

```bash
python3 - "$TICKET_NUMBER" <<'PY'
import json, os, re, sys, base64, urllib.request
key = sys.argv[1]; proj = key.split('-')[0]
base = os.environ['JIRA_BASE_URL'].rstrip('/')
h = {'Authorization': 'Basic ' + base64.b64encode(f"{os.environ['JIRA_EMAIL']}:{os.environ['JIRA_API_TOKEN']}".encode()).decode(), 'Content-Type': 'application/json'}
def call(path, body=None):
    r = urllib.request.Request(base + path, headers=h, data=json.dumps(body).encode() if body else None)
    with urllib.request.urlopen(r, timeout=30) as x: return json.load(x)
f = call(f'/rest/api/3/issue/{key}?fields=summary,components')['fields']
tags = re.findall(r'\[([^\]]+)\]', f['summary'])
comps = [c['name'] for c in f.get('components', [])]
clauses = [f'summary ~ "\\"{t}\\""' for t in tags]
if comps: clauses.append(f'(project = {proj} AND component in ({",".join(chr(34)+c+chr(34) for c in comps)}))')
if not clauses: print('Sem componente nem [tag] no sumário para filtrar bugs; seguir sem histórico.'); sys.exit()
jql = f'issuetype = Bug AND ({" OR ".join(clauses)}) AND key != {key} ORDER BY created DESC'
d = call('/rest/api/3/search/jql', {'jql': jql, 'maxResults': 15, 'fields': ['summary', 'status', 'created', 'resolution', 'priority', 'description']})
print('JQL:', jql); print('TOTAL RETORNADO:', len(d.get('issues', [])))
def txt(n):
    if isinstance(n, dict): return n.get('text', '') + ''.join(txt(c) for c in n.get('content', []))
    return ''.join(txt(c) for c in n) if isinstance(n, list) else ''
for i in d.get('issues', []):
    x = i['fields']
    print(f"- {i['key']} | {x['created'][:10]} | {x['status']['name']} | {(x.get('priority') or {}).get('name','')} | {x['summary']}\n    {txt(x.get('description')).strip()[:300]}")
PY
```

Como usar o resultado:
- Procure **padrões**: o mesmo tipo de falha aparecendo em vários bugs indica a regressão mais provável. Transforme os 1-3 padrões mais frequentes ou mais graves em casos (ou em passos dentro de casos existentes) e cite o bug de origem no campo `objective` (ex: `"Regressão do bug ST-1452"`).
- Bugs duplicados ou migrados contam como **um** padrão.
- Use só bugs **relacionados à funcionalidade do ticket**.
- Isso **não aumenta** o limite de casos da seção 3.1: bugs antigos competem por vaga pelo critério de risco.

#### 2.3. Analisar o(s) Pull Request(s) / Merge Request(s) vinculado(s)

O diff real do dev revela regras de negócio, validações e rotas exatas que não estão escritas na Descrição nem nos Critérios de Aceite.

**Encontrar os PRs/MRs.** Procure links de PR/MR no texto obtido no passo 2 (Descrição, comentários, campo "Development"/"Desenvolvimento"):
```
https://github\.com/[^/\s]+/[^/\s]+/pull/\d+
https://[^/\s]*gitlab[^/\s]*/.+/-/merge_requests/\d+
```
**Preferencial: painel "Development" do Jira (dev-status).** O campo `development` do passo 2 costuma vir vazio (`{}`), mas a API de dev-status enxerga o PR/MR vinculado. Use o `ISSUE_ID` impresso no passo 2:
```bash
# 1) descobre o instance key (o valor genérico "GitLab" NÃO funciona; confirme sempre pelo summary)
curl -sf -u "$JIRA_EMAIL:$JIRA_API_TOKEN" -H "Accept: application/json" \
  "$JIRA_BASE_URL/rest/dev-status/1.0/issue/summary?issueId=<ISSUE_ID>"
# summary.pullrequest.byInstanceType -> a chave é o applicationType; overall.count = 0 => sem PR/MR vinculado

# 2) detalhe (use -G + --data-urlencode: o instance key contém pontos)
curl -sf -u "$JIRA_EMAIL:$JIRA_API_TOKEN" -H "Accept: application/json" -G \
  --data-urlencode "issueId=<ISSUE_ID>" --data-urlencode "applicationType=<instance_key>" \
  --data-urlencode "dataType=pullrequest" "$JIRA_BASE_URL/rest/dev-status/1.0/issue/detail"
# o MR fica em detail[0].pullRequests[] -> id ("namespace/projeto!iid") e url
```
Se vier vazio, **não adivinhe por convenção de branch/título**: siga com a busca abaixo ou peça o link ao usuário.

Se não houver link explícito no ticket nem no dev-status, mas `$GITLAB_TOKEN` e `$GITLAB_BASE_URL` estiverem configurados, pesquise MRs abertos/mergeados pela chave do ticket (`$TICKET_NUMBER`) via API do GitLab (`/api/v4/merge_requests?search=$TICKET_NUMBER&scope=all`). Se não houver PR/MR ainda, pule esta seção e siga só com o ticket.

**Buscar o conteúdo de cada PR/MR:**
- **GitHub:**
```bash
gh pr view "<URL_DO_PR>" --json title,body,additions,deletions,files,state
gh pr diff "<URL_DO_PR>"
```
- **GitLab** (use sempre `$GITLAB_BASE_URL` e `$GITLAB_TOKEN`; nunca hardcode `gitlab.com` a menos que o link seja explicitamente de `gitlab.com`):
```bash
curl -s -H "PRIVATE-TOKEN: $GITLAB_TOKEN" "$GITLAB_BASE_URL/api/v4/projects/<id-ou-path-urlencoded>/merge_requests/<iid>/changes"
```

**Discussão do PR/MR (fonte obrigatória, não pule):** é onde revisores e autor debatem a causa raiz e as mudanças colaterais. Leia só as notas de humanos (descarte `"system": true`):
- **GitLab** (`project_path` = parte do link entre o host e `/-/merge_requests/`, com `/` codificado como `%2F`):
```bash
curl -s -H "PRIVATE-TOKEN: $GITLAB_TOKEN" "$GITLAB_BASE_URL/api/v4/projects/<project_path_url_encoded>/merge_requests/<iid>/notes?per_page=100&sort=asc&order_by=created_at"
```
- **GitHub:** `gh pr view "<URL_DO_PR>" --comments` e `gh api repos/<owner>/<repo>/pulls/<n>/comments` (comentários de review).

Uma causa raiz ou auditoria de impacto discutida na discussão **tem prioridade sobre suposições próprias** ao montar casos, Colateral e riscos.

**O que extrair do diff:**
- Rotas/URLs de front-end adicionadas ou alteradas (use para preencher o `default_url` no JSON do Runner).
- Validações e regras condicionais (`if`/`switch`/regex) não descritas no ticket — candidatas a caso negativo/borda.
- Tratamento de erro explícito (status codes, mensagens, fallbacks de UI).
- Testes automatizados do próprio dev: leia-os para não duplicar como manual algo já coberto por teste unitário trivial, e priorize o que **não** foi testado por ele.

**Conferência obrigatória: o que foi implementado condiz com o card?**
1. **Liste os requisitos do card** (R1, R2...) a partir dos Critérios de Aceite, Descrição e comentários mais recentes.
2. **Compare cada requisito com o diff**:
   - ✅ **Implementado** — o diff cobre o requisito como descrito.
   - ⚠️ **Parcial / diferente** — implementado com comportamento distinto (limite, mensagem, campo ou regra diferente).
   - ❌ **Não encontrado no PR** — sem evidência no diff (pode estar em outro repositório/ticket complementar).
3. **Escopo extra / Colateral**: arquivos alterados no PR que o card não menciona são candidatos a **colateral**, isto é, mudança *arrastada por dependência técnica* para viabilizar o que foi pedido (ex: atualizar a Gem A exigiu atualizar a Gem B; corrigir um XSS exigiu tratar um open redirect no mesmo controller). Use a discussão do PR/MR e os comentários do card para confirmar o motivo. Refatoração oportunista ou melhoria não relacionada **não** é colateral: registre como escopo extra sem respaldo. Se não houver nada, escreva explicitamente "Não houve mudanças além do escopo original". Mudanças que pertencem claramente a outro card devem ser listadas e marcadas como fora do escopo do plano.

Cada ⚠️ ou ❌ vira um caso de alta prioridade (dentro do limite da seção 3.1) e entra no relatório de conformidade do encerramento (seção 6).

**Fontes obrigatórias:** para cada ticket com PR/MR, leia (1) a descrição completa do card, sem truncar, (2) **todos** os comentários do card, (3) o diff completo do PR/MR e (4) a discussão do PR/MR. Pular uma dessas fontes gera plano incompleto. Se uma fonte realmente não existir (ex: card sem PR), diga isso no encerramento. **Nunca invente** dados de Jira/PR/URLs que não foram encontrados nas fontes: o que faltar entra como "pendente" no plano e nos avisos.

Busque os tickets em sequência (um de cada vez), guardando o resultado de cada um antes da análise conjunta.

---

### 3. Analisar o conteúdo combinado dos tickets

Se houver mais de um ticket, cruze as informações antes de gerar qualquer caso:
- Identifique qual ticket cobre qual camada (front-end, back-end, BFF, infra).
- Monte uma visão única da funcionalidade: o que o front-end espera receber vs. o que o back-end entrega (contratos de API, campos, endpoints, mensagens).
- Sinalize inconsistências entre os tickets — viram casos de integração de alta prioridade.

#### 3.1. Classificar o tamanho da feature e definir o limite de casos

Trave um **limite máximo** de casos de teste antes de gerar. Priorize os mais críticos e descarte o resto:

| Tamanho da feature | Sinal no ticket | Limite de casos |
|---|---|---|
| **Pequena** | Bug pontual, ajuste de UI, mudança em 1 endpoint/tela | **2 a 4 casos** |
| **Média** | Nova tela ou fluxo com 2-3 variações, 1 integração | **5 a 8 casos** |
| **Grande** | Múltiplas telas/componentes novos, várias integrações, múltiplos repositórios | **8 a 12 casos** (nunca mais que isso) |

Quando houver múltiplos tickets complementares, classifique pelo **tamanho da funcionalidade combinada**, não pela soma dos tickets.

---

### 4. Gerar o Plano de Testes e alimentar o QA Evidence Runner

A saída desta skill consiste em **dois entregáveis sincronizados**:
1. **Resumo executivo e tabela dos casos no terminal** (Markdown limpo para leitura rápida).
2. **Arquivo JSON estruturado gravado em disco** para alimentar o **QA Evidence Runner** (interface visual onde o QA executa os passos, captura os prints sob demanda no Chrome controlado pelo Playwright e exporta o relatório final em **PDF** e o anexa direto nos tickets do Jira).

#### 4.1. Organização ideal dos Casos de Teste para o Runner

Organize os casos pensando na **fluidez de execução em tela**:
- **Agrupe por fluxo de tela (sequência lógica de navegação):** Comece pelo *Happy Path* de abertura/listagem (`CT-001`), siga pelos filtros/consultas (`CT-002`, `CT-003`...), depois ações de escrita/modais (`CT-004`...) e por último estados de erro/rede (`CT-005`...).
- **Passos atômicos e tabulares:** Nunca junte Ação, Dado e Resultado Esperado na mesma frase. Separe estritamente nas 3 chaves do objeto de passo (`action`, `data`, `expected`) para que a tabela de 4 colunas do Runner fique escaneável.
- **Combine variações da mesma ação:** Se dois cenários testam a mesma tela com dados diferentes (ex: campo vazio e data invertida), consolide em um único `CT-XXX` com linhas sequenciais na tabela de passos.
- **Nunca abrevie casos:** Todo `CT-XXX` deve conter todos os campos preenchidos e todos os passos numerados executáveis.

#### 4.2. Salvar obrigatoriamente o arquivo JSON do QA Evidence Runner

**AÇÃO OBRIGATÓRIA:** Antes de encerrar a resposta, você **DEVE** gravar o plano estruturado em JSON no disco executando um script Python via Bash (ou usando a ferramenta Write) em **ambos** os caminhos abaixo:
1. `/tmp/qa-runner-latest.json`
2. `${QA_RUNNER_SCRATCH_DIR:-/tmp}/plano-<TICKET-ID(s)>.json`

`QA_RUNNER_SCRATCH_DIR` é o diretório de trabalho temporário da execução. Se não estiver configurado, use `/tmp`. Antes de gravar o segundo arquivo, execute `mkdir -p "${QA_RUNNER_SCRATCH_DIR:-/tmp}"`. Assim o destino é sempre explícito e verificável.

**Schema obrigatório do JSON:**

```json
{
  "ticket": "ST-12827",
  "ticket_keys": ["ST-12827"],
  "feature_name": "ST-12827: Nome completo da funcionalidade ou card",
  "context": "Parágrafo em prosa explicando o cenário atual, o problema/necessidade, as regras de negócio principais e o impacto da entrega.",
  "default_url": "https://<host-staging>/rota-identificada-no-ticket-ou-pr",
  "requirements": [
    { "id": "R1", "text": "Requisito do card, em uma frase", "pr_status": "implementado" }
  ],
  "cases": [
    {
      "id": "CT-001",
      "title": "Nome descritivo e direto do caso de teste",
      "priority": "Alta",
      "type": "Funcional",
      "objective": "O que este cenário valida (citar bug ou MR de origem se for regressão)",
      "covers": ["R1"],
      "preconditions": "Estado inicial necessário (perfil, dados no ambiente, DevTools, etc.)",
      "steps": [
        {
          "action": "Ação objetiva do usuário ou sistema",
          "data": "Dado usado (ou '—' se não houver)",
          "expected": "Comportamento ou estado esperado neste passo"
        }
      ],
      "expected": "Resultado final esperado após concluir todos os passos"
    }
  ]
}
```

**Campos de rastreabilidade e multi-ticket:**
- `ticket_keys`: lista com **cada chave Jira individual** (ex: `["ST-13923", "ST-13928", "ST-13969"]`). É para essas chaves que o Runner anexa o PDF. `ticket` continua sendo o rótulo do plano (pode juntar as chaves).
- `requirements`: os requisitos R1, R2… levantados na conferência PR × Card (seção 2.3). `pr_status` aceita só `implementado`, `parcial` ou `nao_encontrado`.
- `covers` (em cada caso): quais requisitos o caso valida. **Todo requisito deve ser coberto por pelo menos um caso**; se algum ficar sem caso (ex: cortado pelo limite da seção 3.1), mantenha-o em `requirements` mesmo assim, pois o relatório o mostra como "Sem cobertura" e isso deve constar nos avisos do encerramento.

**IDs estáveis ao regerar um plano do mesmo ticket:** se já existir `~/qa-evidencias/plano-<TICKET>.json`, leia-o antes e **mantenha o `id` de cada caso que continua existindo, sem renumerar nem reordenar**; casos novos recebem o próximo número livre e casos removidos não têm o ID reaproveitado. O Runner associa status, notas e prints ao `id`, e avisa o QA quando o conteúdo de um caso mudou desde a última execução.

*(Nota sobre `default_url`: se a variável de ambiente `$STAGING_BASE_URL` existir, combine-a com a rota extraída do ticket/PR; caso contrário, coloque `https://` seguido da rota identificada).*

Não finalize a skill sem confirmar que `/tmp/qa-runner-latest.json` foi escrito com sucesso no disco.

#### 4.3. Iniciar o QA Evidence Runner

Após salvar o JSON, tente iniciar o servidor visual via `systemd-run --user` (para rodar fora do sandbox). O serviço do systemd **não herda** o ambiente do shell: as `--setenv=NOME` (sem valor) copiam do shell atual as credenciais do Jira (usadas no botão "Anexar PDF no Jira") e o display (para abrir o Chrome). Sem elas o upload falha com "variáveis não configuradas".

Defina `QA_RUNNER_SCRIPT` como o caminho absoluto de `evidence_runner.py` desta instalação (por exemplo, o arquivo ao lado deste `SKILL.md`). Opcionalmente, defina `QA_RUNNER_PYTHON` para o Python/venv que possui Playwright; o padrão é `python3`. Não use caminhos fixos de outra instalação. Caso o `systemd-run` não esteja disponível, o script/Python não exista ou o serviço falhe, apenas imprima `RUNNER_MANUAL_START` para orientar o usuário no encerramento:

```bash
systemctl --user stop qa-evidence-runner 2>/dev/null || true
fuser -k 8765/tcp 2>/dev/null || true

RUNNER_SCRIPT="${QA_RUNNER_SCRIPT:-$PWD/evidence_runner.py}"
RUNNER_PYTHON="${QA_RUNNER_PYTHON:-python3}"

if command -v systemd-run >/dev/null 2>&1 && [ -f "$RUNNER_SCRIPT" ] && command -v "$RUNNER_PYTHON" >/dev/null 2>&1; then
  systemd-run --user --unit=qa-evidence-runner --collect \
    --setenv=JIRA_BASE_URL --setenv=JIRA_EMAIL --setenv=JIRA_API_TOKEN \
    --setenv=DISPLAY --setenv=WAYLAND_DISPLAY --setenv=XAUTHORITY \
    "$RUNNER_PYTHON" "$RUNNER_SCRIPT" \
    "/tmp/qa-runner-latest.json" 2>/dev/null || echo "RUNNER_MANUAL_START"
else
  echo "RUNNER_MANUAL_START"
fi
```

**Persistência (importante):** o Runner grava plano, estado (status e notas) e prints em uma pasta durável, **`~/qa-evidencias`** (troque com `QA_RUNNER_DATA_DIR`), a cada alteração: `estado-<TICKET>.json`, `plano-<TICKET>.json` e `evidencias-<TICKET>/`. Ao reabrir o Runner com o mesmo `ticket`, ele recarrega status, notas e prints, e nunca sobrescreve um print existente. Fechar o Runner ou reiniciar o computador não perde mais nada; por isso reiniciar o Runner de outro ticket é seguro. Se o plano do mesmo ticket for regerado, os casos de mesmo `id` mantêm status, notas e prints.

**Edição manual no Runner:** o QA pode clicar em **✏️ Editar caso** para alterar título, objetivo, pré-condições, requisitos cobertos, resultado final e **os passos** (editar, adicionar, remover, reordenar) quando o card mudar depois da geração. Detalhes que a skill deve respeitar:
- As edições ficam em `~/qa-evidencias/edicoes-<TICKET>.json` (com o original guardado para "Restaurar original") e o `plano-<TICKET>.json` já reflete o conteúdo editado. **Ao regerar um plano, parta desse `plano-<TICKET>.json`**, não do zero, para não desfazer o trabalho do QA; mantenha os `id` e só altere o que o card realmente mudou.
- Ao reabrir o Runner com um plano gerado idêntico ao que foi editado, a edição do QA é reaplicada. Se o caso foi **regerado com conteúdo novo**, o conteúdo novo vence e a edição antiga fica arquivada em `edicoes-<TICKET>.json` (campo `_superseded`) com aviso na tela.
- Caso que já tinha resultado/prints e teve o conteúdo alterado é marcado para revalidação ("Manter resultado" / "Resetar"). Prints ligados a um passo acompanham o passo reordenado; se o passo for removido, o print vira "Geral".
- Adicionar ou excluir **casos inteiros** não é feito na tela: peça uma regeração à skill (os `id` existentes são preservados).

---

### 5. Priorizar apenas o crítico — não gerar cobertura exaustiva

Use as categorias abaixo como checklist de risco dentro do limite da seção 3.1:
- **Happy path** — sempre incluir 1 caso do fluxo principal completo (nunca cortado).
- **Validação/negativo crítico** — apenas regras que, se falharem, causam erro visível ou dado inconsistente.
- **Integração** — apenas chamadas externas/APIs novas ou alteradas (foco no erro mais provável).
- **Regressão** — alterações em fluxos compartilhados ou padrões identificados no histórico de bugs (2.2).
- **Regra encontrada só no código** — validações descobertas no diff do PR (2.3) ausentes no ticket.
- **UI/estados visuais** — apenas quando houver lógica de negócio embutida (modais de confirmação, bloqueios por status, loading/erro).

Ao terminar, revise a lista: *"se eu cortasse este caso, algo crítico ficaria destestado?"* Se a resposta for não, remova.

---

### 6. Encerramento

Apresente no terminal um resumo direto e bem formatado contendo:
1. **Cabeçalho do Plano:** Chave(s), Título, Contexto resumido e Contagem total de casos (respeitando o limite da seção 3.1).
2. **Visão rápida dos Casos Gerados:** Uma tabela compacta (`ID | Caso de Teste | Prioridade | Tipo | Foco / Risco`) para o QA bater o olho no terminal antes de ir para o navegador.
3. **Risco mais crítico e Avisos:** 1 frase sobre o maior risco coberto + aviso caso haja descrição incompleta, bloqueio nos comentários ou falta de componente/bugs.
4. **Conformidade PR × Card:** Veredito geral (`condiz` / `condiz parcialmente` / `diverge`), lista curta dos requisitos com ✅/⚠️/❌ e arquivo de evidência, escopo extra encontrado e o que ficou sem análise.
5. **Status do QA Evidence Runner:**
   - Confirmação da gravação de `/tmp/qa-runner-latest.json` e `${QA_RUNNER_SCRATCH_DIR:-/tmp}/plano-<TICKET-ID(s)>.json`.
   - Se iniciou sozinho: informe que a interface está aberta em **`http://127.0.0.1:8765`**.
   - Se retornou `RUNNER_MANUAL_START`: informe para o usuário rodar `"${QA_RUNNER_PYTHON:-python3}" "${QA_RUNNER_SCRIPT:-$PWD/evidence_runner.py}" /tmp/qa-runner-latest.json` em uma aba do terminal (com `QA_RUNNER_SCRIPT` apontando para esta instalação).

6. **Pergunta final:** ofereça publicar o plano como comentário no Jira (seção 7). Não publique sem resposta do usuário.

---

### 7. (Opcional) Publicar o plano como comentário no Jira

Ação visível para o time: **sempre pergunte antes** de qualquer POST/PUT de comentário e só execute após confirmação explícita.

1. **Formato:** use o template [`templates/etapa-de-testes.md`](templates/etapa-de-testes.md) (Objetivo macro, Método, Ambiente, Massa de dados, Complexidade/Esforço/Risco, Considerações, Endpoints/Fluxos Impactados, Colateral, Matriz por categoria, Conclusão). Preencha com os mesmos casos do JSON do Runner (mesmos IDs `CT-XXX` na matriz, ou prefixos de categoria conforme o template) e com o resultado da conformidade PR × Card. Status de cada cenário: "Planejado" até haver execução real; "OK"/"NOK" só com evidência registrada no Runner.
2. **Já existe plano nos comentários?** (veja 2.1) Se existir, informe autor e data e pergunte se deve **substituir** (`PUT /rest/api/3/issue/<KEY>/comment/<commentId>`) ou **criar outro** (`POST /rest/api/3/issue/<KEY>/comment`). Se não existir, `POST`.
3. **Corpo em ADF** (a API v3 não aceita Markdown). Gere o JSON ADF com Python (headings, parágrafos, listas, tabelas, `rule`) e mantenha o texto do template, sem narrativa extra.
4. **Assinatura obrigatória** ao final, em ADF: linha divisória (`rule`); parágrafo em itálico `📊 <N> casos de teste gerados — <detalhamento por categoria>`; parágrafo em itálico `📋 Planejado e postado por Claude Code · Skill: gerar-plano-testes · <DD/MM/AAAA>`; nova `rule`.
5. Em planos multi-ticket, publique no ticket principal e informe qual foi usado.

---

## Configuração das Credenciais (Jira / GitLab / Staging)

Caso as variáveis de ambiente não estejam configuradas, oriente o usuário a adicionar no `~/.bashrc` ou `~/.zshrc`:

```bash
export JIRA_BASE_URL="https://suaempresa.atlassian.net"
export JIRA_EMAIL="seu-email@empresa.com"
export JIRA_API_TOKEN="seu-token-aqui"
export GITLAB_BASE_URL="https://gitlab.suaempresa.com"   # opcional, para ler MRs
export GITLAB_TOKEN="seu-token-gitlab"                   # opcional, para ler MRs
export STAGING_BASE_URL="https://staging.suaempresa.com" # opcional, pré-preenche a URL no Runner
```

---

## Fallback sem Jira configurado

Se não for possível buscar o ticket (sem credenciais ou sem acesso), peça ao usuário que cole manualmente:
- **Título da task**
- **Descrição / Contexto**
- **Critérios de aceite**

E gere o plano de testes + grave `/tmp/qa-runner-latest.json` com base nessas informações.
