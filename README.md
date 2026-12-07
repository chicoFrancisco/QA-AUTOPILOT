# QA AUTOPILOT

> Planejamento, execução guiada e evidências de testes manuais em um único fluxo.

![Prévia do QA AUTOPILOT](docs/images/runner-demo.png)

O **QA AUTOPILOT** transforma um plano de testes em uma interface local para o QA executar cenários, registrar resultados, anexar evidências por passo e gerar um relatório em PDF. Quando configurado com Jira, o relatório também pode ser anexado diretamente aos tickets.

Ele foi pensado para reduzir o trabalho operacional de QA — montagem de plano, organização de prints, atualização de status e elaboração de relatório — sem substituir a análise crítica de quem testa.

## O que ele entrega

- Execução manual guiada por casos e passos de teste.
- Status por cenário: `PASS`, `FAIL`, `BLOCKED` e `NOT_RUN`.
- Captura de tela pelo Chrome controlado pelo Playwright.
- Upload, colagem e arrastar/soltar de imagens como evidência.
- Vínculo de evidência ao passo correspondente.
- Edição manual de casos e passos, com aviso de revalidação quando necessário.
- Persistência de plano, status, observações e evidências entre execuções.
- Matriz de rastreabilidade entre requisitos e casos de teste.
- Relatório HTML/PDF pronto para compartilhamento.
- Anexo opcional do PDF nos tickets Jira.

## Prévia

A imagem acima foi gerada a partir da própria interface com o plano demonstrativo incluído no repositório. O layout apresenta o navegador de execução, o progresso, a matriz de requisitos e os casos de teste com suas evidências.

## Pré-requisitos

- Python 3.10 ou superior.
- Acesso à internet apenas para instalar o navegador do Playwright e, durante a execução, acessar o sistema sob teste.
- Google Chrome instalado é opcional; o Chromium do Playwright também funciona.

Para anexar relatórios no Jira, também são necessárias as credenciais descritas em [Integração com Jira](#integração-com-jira).

## Instalação

Clone o repositório e crie um ambiente virtual:

```bash
git clone https://github.com/chicoFrancisco/QA-AUTOPILOT.git
cd QA-AUTOPILOT

python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

## Executar a demonstração

O repositório inclui [test_plan.json](test_plan.json), um plano fictício com dois casos de teste. Ele abre `https://example.com` apenas para demonstrar o fluxo.

```bash
QA_RUNNER_DATA_DIR="./qa-evidencias-demo" \
  .venv/bin/python evidence_runner.py test_plan.json
```

Abra [http://127.0.0.1:8765](http://127.0.0.1:8765) se a janela não for aberta automaticamente.

> O diretório definido em `QA_RUNNER_DATA_DIR` guarda o estado e as evidências. Para uso real, escolha uma pasta durável e fora do controle de versão.

## Como usar

1. Prepare um plano JSON conforme o contrato abaixo.
2. Inicie o Runner informando o arquivo.
3. No campo **Navegador de execução**, informe a URL do sistema e clique em **Abrir sistema no Chrome**.
4. Execute cada passo, capture ou anexe evidências e registre observações.
5. Marque cada caso como `PASS`, `FAIL` ou `BLOCKED`.
6. Clique em **Abrir relatório** para revisar ou baixar o PDF.
7. Se o Jira estiver configurado, use **Anexar PDF no Jira** no relatório.

## Estrutura do plano de testes

O Runner recebe um arquivo JSON. Os campos principais são:

```json
{
  "ticket": "QA-123",
  "ticket_keys": ["QA-123"],
  "feature_name": "Nome da funcionalidade",
  "context": "Contexto resumido da entrega.",
  "default_url": "https://staging.exemplo.com/rota",
  "requirements": [
    { "id": "R1", "text": "Regra de negócio", "pr_status": "implementado" }
  ],
  "cases": [
    {
      "id": "CT-001",
      "title": "Executar fluxo principal",
      "priority": "Alta",
      "type": "Funcional",
      "objective": "Validar o fluxo principal.",
      "covers": ["R1"],
      "preconditions": "Usuário autorizado e massa disponível.",
      "steps": [
        {
          "action": "Abrir a tela",
          "data": "—",
          "expected": "A tela é exibida corretamente."
        }
      ],
      "expected": "O fluxo é concluído com sucesso."
    }
  ]
}
```

Os IDs de caso devem seguir o formato `CT-001`, `CT-002` e assim por diante. O Runner valida o plano na inicialização e informa erros de contrato antes de abrir o servidor.

## Integração com Jira

O envio do PDF é opcional. Para habilitá-lo, defina as variáveis no ambiente antes de iniciar o Runner:

```bash
export JIRA_BASE_URL="https://suaempresa.atlassian.net"
export JIRA_EMAIL="seu-email@empresa.com"
export JIRA_API_TOKEN="seu-token-do-jira"
```

Use `ticket_keys` para informar cada ticket que deverá receber o anexo. Nunca versione tokens, arquivos `.env` ou evidências reais.

## Variáveis de ambiente

| Variável | Finalidade | Padrão |
|---|---|---|
| `QA_RUNNER_DATA_DIR` | Diretório durável para estado, plano e evidências | `~/qa-evidencias` |
| `QA_RUNNER_PORT` | Porta da interface local | `8765` |
| `JIRA_BASE_URL` | URL base da instância Jira | — |
| `JIRA_EMAIL` | Conta usada para anexar o PDF | — |
| `JIRA_API_TOKEN` | Token de API do Jira | — |

## Estrutura do projeto

```text
.
├── evidence_runner.py       # Aplicação local do Runner
├── test_plan.json           # Plano demonstrativo
├── requirements.txt         # Dependências Python
├── SKILL.md                 # Workflow de geração assistida de planos
└── docs/images/runner-demo.png
```

## Portabilidade

O Runner e o contrato JSON não dependem de um modelo de IA específico. Claude, Codex, Gemini ou outra ferramenta podem gerar o plano desde que respeitem o schema. O arquivo `SKILL.md` é um workflow de referência e pode precisar de adaptação para o mecanismo de skills e permissões de cada plataforma.

## Segurança e privacidade

- O servidor escuta apenas em `127.0.0.1`.
- O Runner restringe `Host` e `Origin` para reduzir risco de CSRF e DNS rebinding.
- Dados de execução podem conter informações sensíveis; escolha com cuidado onde armazenar evidências e PDFs.
- Não inclua credenciais, relatórios reais ou prints com dados pessoais no Git.

## Próximos passos sugeridos

- Adicionar testes automatizados para a validação do plano e as rotas HTTP.
- Criar adaptadores de geração de planos para cada ferramenta de IA usada pelo time.
- Versionar exemplos de planos por tipo de fluxo: API, back-office, mobile e integração.

## Licença

Defina a licença antes de publicar o repositório. Para projetos abertos e reutilizáveis, a licença MIT costuma ser uma opção simples.
