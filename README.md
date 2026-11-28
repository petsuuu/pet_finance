## Diagnóstico rápido das divergências (Auditoria v2.1)

Os snapshots na versão candidata `0.4.0` usam **16 grupos estáveis por seção**,
calculados a partir do identificador do registro e de SHA-256. Cada seção
mantém o hash completo e inclui um manifesto de contagem e hash por grupo.
Se uma comparação encontrar divergência, `changed_buckets` mostra somente
os grupos alterados. Nenhum identificador de lançamento ou conteúdo financeiro
adicional é publicado por esse diagnóstico. O agrupamento reduz o conjunto
que precisa de investigação manual; não justifica omitir a verificação completa.

O `schema_version` de snapshot passa de 1 para 2. É necessário capturar
um novo snapshot pré-deploy do mesmo formato e guardá-lo com integridade;
a comparação entre formatos diferentes é rejeitada. A PR #51 (formato 1)
ainda não foi publicada, portanto não há snapshot de produção legado.

## Auditoria Inteligente v2 (snapshots financeiros)

Antes de qualquer deploy manual autorizado, capture o snapshot usando a ferramenta
MCP `financial_audit_snapshot` ou `GET /api/v1/audit/financial-snapshot`.
Guarde **o objeto de resposta completo** de fonte autenticada. Após o deploy,
chame `compare_financial_audit(baseline=..., include_hidden=true)` no MCP 0.5.0
ou `POST /api/v1/audit/financial-snapshot/compare` com
`{"baseline": <objeto anterior>}`. No MCP 0.5.0, a captura integral também
exige `financial_audit_snapshot(include_hidden=true)`. O comparador captura os
dados atuais e retorna `MATCH` ou `REVIEW_REQUIRED` com contagens/hashes SHA-256 por seção
e saldos alterados por conta. Nunca execute pagamentos, transferências ou
correções a partir de resultados sem revisão e autorização.

**Consistência:** cada captura executa todas as leituras dentro de uma
transação PostgreSQL `REPEATABLE READ READ ONLY`, incluindo contas ativas e
inativas, saldos de todas as contas, lançamentos ativos/arquivados e o histórico
completo de auditoria. São calculados hashes sobre linhas completas com
ordenação determinística. O conjunto `account_balances` inclui contas
excluídas do resumo. O retorno não carrega listas de milhares de transações.

**Escopo e limitações:** ambas as rotas exigem autenticação e não armazenam
snapshots. O comparador só pode confrontar o snapshot fornecido com o estado
atual; o operador deve preservar a origem confiável do snapshot anterior.
Qualquer mudança entre capturas, inclusive movimentação legítima de outro
usuário, exige revisão. Hash igual não prova conciliação bancária, nem
dispensa validar sucesso do deploy, versão MCP e o painel de qualidade.
A PR #51 prepara a versão `0.3.0` para publicação futura **em lote**;
merge e deploy exigem autorizações separadas e o Auto-Deploy deve ficar OFF.

## Versionamento do plugin Pet Finance MCP

A versão do conector é a versão do pacote `pet-finance` definida em
`pyproject.toml` (atualmente candidata: **0.2.1** na PR #50; a versão 0.2.0 foi publicada). Ela pode ser
consultada por OAuth via a ferramenta somente leitura `plugin_info`, e é
anunciada em `serverInfo.version` no handshake MCP.

Adote [Versionamento Semântico](https://semver.org/lang/pt-BR/):
correções compatíveis usam **PATCH**; novas ferramentas/campos compatíveis usam
**MINOR**; alterações incompatíveis usam **MAJOR**, após plano de migração
aprovado. Sempre atualizar `pyproject.toml`, `CHANGELOG.md` e testes de
compatibilidade quando o conector MCP for atualizado. A versão do pacote
`mcp` (SDK) é distinta da versão do plugin Pet Finance: o SDK permanece
fixado em `1.30.0` nesta evolução.

**Segurança de release:** a criação ou aprovação da PR não publica uma
versão. Manter Auto-Deploy desligado; merge e deploy exigem autorizações
separadas. Após deploy autorizado, conferir o `plugin_info` instalado, a
integridade de todos os saldos, lançamentos ativos/arquivados e histórico
de auditoria; somente depois planejar a tag/release da versão.

## Dashboard de qualidade dos dados (somente leitura)

O mesmo diagnóstico pode ser consultado diretamente no ChatGPT por meio da ferramenta MCP `data_quality_dashboard(limit=100)`, com autenticação OAuth e sinalização explícita de operação somente leitura. Ela utiliza o mesmo endpoint e não altera saldos, históricos, contas ou recorrências. A função fica disponível no conector após novo deploy autorizado.


`GET /api/v1/dashboard/data-quality?limit=100` exige o mesmo Bearer token das demais APIs e organiza os resultados da auditoria `/api/v1/audit/integrity` em três seções: conciliação de saldos, possíveis duplicidades e contas de recorrências pendentes. Cada seção informa gravidade (`OK`, `REVIEW` ou `CRITICAL`), contagem total, itens para revisão e se a amostra foi truncada pelo limite (1 a 500). Diferenças de saldo têm prioridade sobre os demais alertas. Não classifica duplicatas como erro confirmado nem modifica dados. Esta versão é um **endpoint JSON**, não uma tela web; não existe interface própria no repositório.

# Pet Finance

## Cancelamento com prévia e estabelecimentos

`POST /api/v1/recurrences/{id}/cancel` recebe `effective_date` e `preview` (padrão
`true`). A prévia lista as previsões pendentes afetadas sem gravar. Com `preview=false`,
a regra termina antes da data indicada e os lançamentos PENDING vinculados desde essa
data ficam CANCELLED. Pagamentos anteriores, inclusive antecipados, atrasos antes da
data e parcelamentos são preservados. IDs e auditoria permanecem disponíveis. Não há
exclusão física e repetir o cancelamento não cria novos lançamentos.

`POST /api/v1/merchants/setup` cadastra nome conhecido, `aliases` confirmados do
cartão/Pix e `default_category_id`. `GET /api/v1/merchants/resolve?raw_name=...`
normaliza caixa, acentos e separadores e procura apenas aliases cadastrados. Não há
classificação por aproximação ou busca externa automática. Um alias não pode pertencer
a dois estabelecimentos do mesmo usuário. `PATCH /api/v1/merchants/{id}` altera a
categoria habitual, sem alterar lançamentos anteriores.

Novos lançamentos podem informar `merchant_id`. Para despesas sem categoria explícita,
usa-se a categoria habitual ativa; uma categoria explícita sempre prevalece, pois o
produto comprado pode diferir da atividade habitual. Intermediadoras genéricas devem
ser esclarecidas antes de cadastrar aliases. As ferramentas MCP expõem a prévia de
cancelamento, consulta, resolução, cadastro e atualização de estabelecimentos.

Execute `alembic upgrade head` antes da versão com estas ferramentas. A migração
0005 adiciona cadastro e vínculo opcional; não recategoriza dados antigos.

API financeira pessoal em Python 3.12, FastAPI, SQLAlchemy 2 e PostgreSQL.
Sprint 1: contas, categorias, transações e auditoria. O CloFin permanece a fonte
oficial até conciliação e validação da migração.

## Executar localmente

```bash
cp .env.example .env
# Edite API_TOKEN com um token longo e aleatório.
docker compose up --build
```

A API fica em http://localhost:8000/docs; `/health` consulta o banco.
Nas rotas `/api/v1`, envie `Authorization: Bearer SEU_TOKEN`.
O Compose aplica as migrações e cria um usuário local e a conta Carteira.
O volume `postgres_data` mantém os dados entre reinícios.
Credenciais do Compose são apenas para desenvolvimento local; não publique
esse ambiente na internet. A autenticação é de usuário único nesta versão.

## Primeiro lançamento

1. `GET /api/v1/accounts`: copie o `account_id` da Carteira.
2. `POST /api/v1/categories`: `{"name":"Combustível"}`; copie o `category_id`.
3. `POST /api/v1/transactions`:

```json
{
  "type": "EXPENSE",
  "status": "POSTED",
  "description": "Gasolina de teste",
  "amount": "50.00",
  "transaction_date": "2026-10-04",
  "account_id": "UUID_DA_CONTA",
  "category_id": "UUID_DA_CATEGORIA",
  "idempotency_key": "teste-gasolina-001"
}
```

4. Consulte as transações, o saldo em `/accounts` e `/audit/transactions`.
5. Cancele o teste em `POST /transactions/{id}/cancel`.

Valores são Decimal e retornam como strings. Apenas transações POSTED afetam o
saldo; cancelamento mantém o registro e reverte seu efeito. PENDING não afeta o saldo.
Não há exclusão física. Contas e categorias podem ser desativadas por PATCH.
Saldo inicial é definido apenas na criação da conta. Ajustes negativos e transferências
ficam para etapas seguintes; a API os rejeita por enquanto para evitar efeitos ambíguos.

A chave de idempotência é obrigatória na criação de transações. Repetir a chave e
payload retorna a transação existente; alterar o payload retorna 409. A resposta
repetida reflete o estado atual da transação. Escritas concorrentes do mesmo usuário
são serializadas por advisory lock PostgreSQL. Duplicidade com score >= 0,90 retorna
409; `force=true` permite um segundo gasto real após revisar o aviso.
PATCH e cancelamento não usam chave de idempotência nesta sprint.

## Desenvolvimento e validação

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
ruff check .
ruff format --check .
mypy app migrations tests
# Use um PostgreSQL exclusivo e descartável para testes:
export DATABASE_URL=postgresql+psycopg://pet:local_dev_only@localhost:5432/pet_test
export API_TOKEN=test-token
pytest -q
```

Os testes APAGAM tabelas da base informada, validam saldo, Decimal, auditoria,
cancelamento, duplicidade, idempotência concorrente e upgrade/downgrade Alembic.
O GitHub Actions executa a mesma suíte em PostgreSQL 16.

`schema.sql` é a especificação original; Alembic 0001 a aplica integralmente e
0002 acrescenta idempotência e unicidade das categorias raiz. As tabelas futuras
existem no schema, mas não possuem endpoints ou motores implementados.

## Próximas etapas

Recorrências e parcelas (PF-301/PF-303), transferências, tags, dashboard,
importação conciliada CloFin, MCP e backups restauráveis. Nenhum dado real ou
segredo deve entrar no repositório público. A planilha enviada não foi importada.

## Sprint 2: planos financeiros

`POST /api/v1/recurrences` e `GET /api/v1/recurrences` criam/listam regras
mensais. Campos: description, account_id, expected_amount, due_day (1–31),
start_date; category_id, end_date, tolerance_amount e notes são opcionais.
`PATCH /api/v1/recurrences/{id}` altera valor, vencimento e atividade.
Dias inexistentes são ajustados ao último dia do mês, incluindo anos bissextos.
A próxima ocorrência é calculada a partir da data inicial e recalculada a partir
 da ocorrência existente quando o vencimento muda.

`POST /api/v1/installments` e `GET /api/v1/installments` criam/listam planos
com description, account_id, installment_amount, total_installments e
first_installment_date. O total é calculado com Decimal. Listagens aceitam limit/offset.

Ambos exigem Bearer token, validam referências e geram audit log. Criar planos
não gera transações nem altera saldo. Geração de parcelas e auditoria diária
ficam para a sprint 3. Idempotência e detecção de duplicidade de transações
já estão implementadas na sprint 1; criação de planos não é idempotente.

## Sprint 3: geração e auditoria

`POST /api/v1/installments/{id}/generate` gera parcelas PENDING, com numeração
única e datas ancoradas no dia original. Reexecução e concorrência não duplicam
parcelas, incluindo as canceladas. Não altera o saldo até o pagamento.
`GET /api/v1/audit/installments?identity=<id>` verifica datas, valores e parcelas ausentes.
`GET /api/v1/audit/recurrences?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD`
consulta ocorrências mensais (janela máxima de 366 dias); as_of é opcional.
Pagamentos são conciliados por recurrence_id e transaction_date igual ao vencimento;
pagamentos antecipados devem preservar essa data financeira. Esta auditoria é
uma consulta: agendamento diário depende da hospedagem e ainda não foi instalado.
`POST /api/v1/tags` cria uma tag com name; `GET /api/v1/tags` lista tags.
Transações aceitam tags como lista de UUIDs e recurrence_id opcional.
`GET /api/v1/transactions?tag=<uuid>` filtra por tag. Vínculos geram auditoria.

## Sprint 4: dashboard mensal

`GET /api/v1/dashboard/monthly?year=2026&month=10&as_of=2026-10-04&safety_margin=100`
retorna saldo na data, receitas e despesas realizadas, resultado mensal,
compromissos pendentes, receitas previstas, dinheiro livre, projeção e top 5 categorias.
Valores monetários usam Decimal e são retornados como strings. Meses anteriores
usam o último dia como as_of padrão; o mês atual usa hoje em São Paulo.

Saldo inclui saldo inicial e lançamentos POSTED até as_of. Resultado mensal
exclui saldo inicial, transferências, ajustes e pagamento de cartão; estornos
reduzem despesas. Compromissos incluem despesas PENDING até o fim do mês,
inclusive atrasadas, e regras mensais sem ocorrência vinculada no mês.
Parcelas geradas já são transações e não são contadas novamente. Regras com
ocorrência vinculada, inclusive cancelada, não adicionam previsão virtual.

Dinheiro livre = saldo − compromissos − margem. Projeção de saldo no fim do mês
= saldo + receitas previstas − compromissos. A margem é apresentada separadamente
na projeção após margem; não é tratada como gasto. Não há estimativa de gastos
variáveis futuros. Poupança efetiva retorna null: não pode ser deduzida do resultado.
Planos de parcelas ainda não gerados não entram nos compromissos. Categorias
sem classe são exibidas como não classificadas. Nenhum dado real é importado aqui.

## Sprint 5: importação CloFin

`POST /api/v1/imports/clofin/preview` valida um snapshot JSON com accounts,
categories e transactions das listagens CloFin, sem gravar.
`POST /api/v1/imports/clofin/commit` importa atomicamente e registra um lote.
`GET /api/v1/imports/{batch_id}/reconciliation` compara valores, tipos, status,
datas, contas e categorias. Reimportar IDs iguais não duplica; alterações da
origem geram conflito e exigem conciliação explícita. Não remove dados existentes.

O importador suporta BRL, receitas/despesas/estornos/rendimentos e ajustes
positivos. Transferências, cartões, ajustes negativos ou referências ausentes
são bloqueados. Contas são mapeadas por nome e saldo inicial; categorias por
nome e hierarquia. Recorrências/parcelamentos descritos em notas são preservados
como transações, sem inferir regras ou gerar novas parcelas. Notas preservam
as marcações originais; extração de tags a partir de texto exige revisão.

Use somente banco privado. O snapshot real não deve entrar no GitHub público.
A conciliação por lote não prova saldo global nem migração completa; valide
saldo de cada conta e referências antes de mudar a fonte oficial.


## ChatGPT MCP connection (OAuth)

MCP is disabled until both `MCP_PUBLIC_URL` and `MCP_LOGIN_PASSWORD` are configured.
The existing REST API keeps using `API_TOKEN`. The MCP connection does not accept
that token and never exposes it to ChatGPT.

1. Deploy this version; Alembic creates `oauth_records` without changing financial rows.
2. In Render → Environment, set `MCP_PUBLIC_URL` to your HTTPS origin (no trailing
   path), e.g. `https://your-service.onrender.com`. Set `MCP_LOGIN_PASSWORD` to a
   separate randomly generated secret of at least 24 characters. Save and redeploy.
3. In ChatGPT → Plugins → Add → Create custom MCP server, use the name **Pet Finance**,
   URL `https://your-service.onrender.com/mcp`, and **OAuth**.
4. Use dynamic client registration (DCR) if the advanced settings offer a choice.
   No client secret or client ID is entered manually. The server advertises DCR.
5. Complete the OAuth login on the Pet Finance page using `MCP_LOGIN_PASSWORD`,
   then authorize the finance scope (read, create, update). Never paste this password
   or `API_TOKEN` into a conversation or the public repository.
6. Test **list_accounts** and the monthly dashboard first. Verify the returned data
   before requesting real writes. Tools are available only after authentication.

Tools: `list_accounts`, `list_categories`, `list_tags`, `list_transactions`,
`monthly_dashboard`, `list_recurring_and_installments`, `create_transaction`,
`update_transaction`. No delete or duplicate-check bypass is exposed. Existing
CloFin installments are transactions; migration does not automatically create
recurrence rules or installment plans.

The OAuth server is for the configured single owner (`USER_ID`), not a multiuser
product. It supports ChatGPT HTTPS callbacks on `chatgpt.com` (the stable callback
or `/connector/oauth/{callback_id}`); other clients require an explicit code change
and review of their exact callback. Authorization uses S256 PKCE, browser-bound
consent with CSRF and Origin checks, two-minute single-use codes, one-hour access
tokens, and rotating refresh tokens valid for 30 days. Concurrent renewals or a
retry after a lost response reuse the same successor tokens for at most 30 seconds;
they do not create additional tokens or extend expiry. After that window, the old
refresh token is rejected. Revoking the successor prevents retry from restoring it.
Tokens are stored only as
SHA-256 hashes in PostgreSQL. The login form and token responses use no-store.

Client registration, authorization starts and login attempts are limited globally
for this owner over five-minute windows. Login attempts are limited to 20; a flood
can temporarily prevent login until the window expires. Tokens and registered
clients survive restart. Changing `MCP_LOGIN_PASSWORD` invalidates all outstanding
clients, codes and tokens; reconnect ChatGPT afterward. Clear both MCP variables
to disable the integration without modifying financial data.

Future full snapshot reconciliation still compares against the original imported
values: intentional edits such as a payment update can report differences from
that historical snapshot. Do not reimport it to undo those edits.

### Recorrências pelo MCP

`setup_recurrence` cria uma regra mensal ou anual (`frequency=YEARLY`, `month_of_year` obrigatório) e vincula explicitamente os IDs de lançamentos já
existentes (um por mês). Consulte conta, categoria, valores e datas antes de configurar;
use `end_date` para respeitar o período de continuidade confirmado. Repetir a mesma
configuração com os mesmos IDs reutiliza a regra. Os pagamentos existentes mantêm seus
valores, status e datas reais, inclusive pagamentos antecipados dentro do mês.

`generate_recurrence` cria somente ocorrências pendentes que faltam no período solicitado
(até 366 dias), respeitando início/fim da regra. Meses vinculados, inclusive cancelados,
não são gerados novamente. A operação não cria um cron: execute-a pelo conector ou por
um agendamento autenticado. Após atualizar o servidor, atualize as ferramentas do plugin
Pet Finance para carregar essas duas operações.


`update_recurrence` edita a regra existente por ID: use `end_date` para estender o
horizonte confirmado ou `active=false` para interromper novas gerações. Mantém
vínculos, datas e valores dos lançamentos existentes; previsões já registradas não
são canceladas automaticamente. A edição é serializada com a geração. Regras anuais
só geram e entram na projeção no mês de renovação. Atualize as ferramentas do plugin
após publicar para carregar a edição e o novo esquema de configuração.
## Agenda mensal resumida

`GET /api/v1/dashboard/agenda?year=2026&month=10&as_of=2026-10-05` reúne despesas
avulsas, recorrências e parcelas numa lista por data, com totais de pagos, pendentes e
atrasados, contas do dia e próximos sete dias. Pendências registradas de meses anteriores
continuam visíveis. A ferramenta MCP `monthly_agenda` disponibiliza a mesma leitura.

`recorded=false` e `missing_forecasts` identificam ocorrências esperadas que ainda não
têm lançamento; a consulta não grava nada. Ocorrências vinculadas, inclusive pagas ou
canceladas, impedem outra previsão na agenda. Estimativas ausentes são buscadas apenas
no mês solicitado. Datas dos registros são as datas dos lançamentos, não um vencimento
ou data de pagamento reconstruídos. Transferências, pagamentos de cartão e ajustes
técnicos de saldo não entram nos totais de consumo.

## Parcelas importadas e saldo diário

`POST /api/v1/installments/setup` / MCP `setup_installment` adota parcelas já registradas.
O corpo inclui a configuração do plano, `links` com `transaction_id` e `number`, e
`preview=true` por padrão. A aplicação vincula os IDs sem alterar descrição, valor,
data, categoria ou status. Repetir a mesma configuração não cria outro plano.
`first_installment_date` é a data planejada da parcela 1; `first_tracked_number` informa
o primeiro número cujo histórico está comprovado. Geração, agenda e auditoria respeitam
esse limite, evitando inventar parcelas antigas. Um histórico parcial deixa
`total_amount` desconhecido. Os valores reais podem diferir do valor nominal do plano.

`GET /api/v1/dashboard/cashflow?as_of=2026-10-06&safety_margin=0` / MCP `daily_cashflow`
retorna o saldo consolidado por dia até o fim do mês, entradas e saídas esperadas,
menor saldo e primeira data negativa. O saldo inicial considera apenas pagamentos
registrados até a data consultada; movimentos futuros não entram duas vezes.
Pendências antigas são projetadas no dia consultado, uma hipótese indicada no resultado.
Previsões ausentes de regras e planos ativos são estimativas, sem gravação, respeitando
vínculos existentes e cancelamentos. Transferências internas não alteram o saldo total.
Receitas previstas não são dinheiro recebido; novos gastos variáveis não são estimados.
Execute a migração 0006 antes de usar a configuração de parcelas importadas.


### Monthly category budgets

Owner-scoped budget APIs and MCP tools persist monthly caps, historical evidence,
manual overrides and usage warnings. monthly_dashboard exposes category_budgets
and budget_planning through existing connections. Proposals use the median of up
to three preceding observed complete calendar months, net of refunds, excluding
identified vacation history. Direct categories are counted once, without parent
rollup; technical adjustments and income-only categories are excluded. Known
recurring/installment commitments are protected. Flexible spending receives a
10% reduction except Refeições fora, which may be necessary for work. Values round
up to R$5. All current consumption, including vacations, counts against usage.
Missing evidence means NEEDS_REVIEW. Existing caps never automatically increase.

For this personal deployment, migration 0007 initializes the configured owner's
current-month budgets and R$500 savings target when their ledger contains
transactions, as explicitly requested. Other owners and empty ledgers are
untouched. Only budgets/preferences/audit entries change. With preferences enabled,
a CHATGPT/MANUAL transaction initializes missing current-month caps using updated
history; reads never write. Manual overrides are preserved. Future months wait
for observed history. The target is a plan, not a transfer. Dashboard planning
subtracts remaining allowances, the target and safety margin from forecast closing
balance and flags negative liquidity. Forecast income is not authorization to
spend, and no bank reconciliation is implied.


### Immediate purchase simulation

GET `/api/v1/dashboard/purchase-check` and read-only MCP `check_purchase` accept
amount, optional active category and nonnegative safety_margin. They simulate
immediate payment today through month end, without recording any transaction.
The maximum respects current cash minus today's obligations (ignoring today's
unreceived inflows), the lowest dated forecast, category remaining and the monthly
plan with savings target. A purchase consumes its category's existing planned
allowance rather than deducting it twice. Missing limits require review.

Results distinguish NAO_RECOMENDADO, REVISAR and CABE_NO_CENARIO, with reasons,
post-purchase balance, first shortfall date and five upcoming obligations plus total
count. A shortfall does not prove a specific bill will go unpaid. Consolidated
projection does not establish liquidity in a particular account or guarantee
future income. No credit financing, intraday ordering or unknown bank charges are
assumed. monthly_dashboard exposes spending_today as a general summary usable
through existing connections. Purchase simulations require today's São Paulo date.


### Recovery from negative balance

Read-only GET `/api/v1/dashboard/recovery-plan` and MCP recovery_plan provide
conditional recovery and savings dates through month end, expected inflows, protected
obligations, remaining variable spending, and suggested reductions. monthly_dashboard
also embeds the plan for existing connections. Safety margin and a user-provided
estimated bank-charge amount may be supplied; unknown charges are explicitly
excluded rather than inferred. Neither amount creates a transaction or transfer.

Recovery dates require the forecast to remain above the margin through the horizon.
The variable-spending scenario distributes remaining monthly allowances evenly per
day (cent rounding reconciled on the final day), not inferred bill due dates. A
separate scenario suggests proportional cuts only to remaining SUPERFLUOUS allowances,
excluding Refeições fora. Existing pending bills and essential categories are untouched.
Unresolved shortfall is explicit. Optional spending is deferred while recorded cash
is negative. A savings date requires future balances to cover the goal and margin;
saving today is never recommended based on today's unreceived inflow. Dates are
conditional on actually receiving income and checking the balance. No bank
reconciliation, intraday sequencing, interest rate, credit availability or savings
transfer is assumed. Null dates mean no demonstrated recovery within this month.


### Three-month category comparison

monthly_dashboard.category_comparison includes all active expense categories and
archived categories with paid expense/refund activity in the selected month plus
two preceding months. Direct-category net consumption counts POSTED expenses minus
refunds, with real dates through as_of; parent categories do not roll up children.
Uncategorized consumption is included. Technical adjustments, card payments,
transfers, income, pending and cancelled entries are excluded. Identified vacations
remain in actual consumption and are separately disclosed.

Monthly totals label the current month partial. Trends and percentage changes use
the same day-of-month cutoff in the preceding month, clamped to its calendar end.
Missing observed history or nonpositive prior net spending yields no comparable
percentage or savings claim. History coverage is inferred from earliest recorded
transaction and never certifies bank completeness. Lower spending is not confirmed
saving, especially around advance payments and refunds. Reads do not write.


### Recurring spending radar

monthly_dashboard.recurring_radar discloses recurring payment amounts, annual
reference run rates, monthly equivalents and estimated unpaid costs over the next
12 months respecting rule dates/frequency and represented paid/cancelled occurrences.
Only identified subscriptions classified as optional are review candidates; use and
contract terms must be checked before any cancellation. An annual service is never
treated as 12 annual charges, and reference annual cost is distinct from the actual
12-month schedule.

Ending installments use explicit plans or migrated PAR markers with x/y evidence
and a unique final recorded installment. Ambiguous totals/numbers require review.
The next-six-month list identifies potential monthly release after the last planned
installment, not confirmed payoff or spendable cash. All suggestions are read-only.
Growth requires three observed complete preceding calendar months and two consecutive
increases; incomplete history yields no persistent-growth claim. Actual vacation
spending stays visible. No new forecasts, cancellations or financial mutations.


## Transferências e conciliação (0.5.0)

- POST /api/v1/transfers: account_id, target_account_id, amount,
  transaction_date, description e idempotency_key. Registra movimentação já
  realizada; não executa operações bancárias.
- POST /api/v1/reconciliation/preview: account_id, observed_balance e reason.
  A prévia não altera o saldo. Confira a diferença antes de confirmar.
- POST /api/v1/reconciliation/commit: mesmos campos, expected_balance,
  preview_token e idempotency_key. Prévia divergente exige nova conferência.
- No MCP, use `request_movement_approval` com o corpo completo da operação.
  Abra o link do Pet Finance, autentique-se com a senha de conexão e confira os
  dados antes de clicar em **Aprovar lançamento**. Volte ao chat para concluir
  pelo `create_transfer` ou `reconciliation_commit`, com o mesmo corpo,
  `approval_id` e `confirmed=true`. A aprovação expira em dez minutos e fica
  vinculada ao cliente OAuth, à operação e à chave de idempotência.
- O token HMAC da prévia vincula a conciliação ao saldo registrado e aos dados
  conferidos. A aprovação do titular ocorre no navegador. Chamadas REST diretas
  usam a credencial administrativa separada e devem ser autorizadas pelo seu operador.
- Listas, histórico, qualidade e prévia de conciliação no MCP protegem contas
  ocultas por padrão. Solicite `include_hidden=true` para uma consulta explícita.
  Snapshots, sua comparação e o histórico de rebases requerem esse opt-in
  porque cobrem todo o livro financeiro.
- A migração 0011 aceita ADJUSTMENT negativo. Downgrade é bloqueado se
  houver ajustes negativos; nunca apague lançamentos para forçar reversão.
- Antes da publicação, faça backup, valide migração em cópia isolada e compare
  snapshots financeiros. Merge e deploy requerem autorização separada.
