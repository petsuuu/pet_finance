"""MCP tools reuse the authenticated REST handlers and their ledger safeguards."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from importlib.metadata import version as package_version
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from anyio import to_thread
from fastapi import FastAPI
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl
from sqlalchemy import Engine

from app.core.config import Settings
from app.schemas.inputs import (
    AccountCreate,
    AccountPatch,
    CategoryCreate,
    CategoryPatch,
    TransactionAccountReassign,
    TransactionCreate,
    TransactionPatch,
)
from app.schemas.merchants import MerchantLearn, MerchantPatch, MerchantSetup
from app.schemas.plans import (
    InstallmentSetup,
    RecurrenceCancel,
    RecurrenceGenerate,
    RecurrencePatch,
    RecurrenceSetup,
)
from app.services.budgets import BudgetGenerate, BudgetSet, SavingsTargetSet
from app.services.finance_rebase import FinancialRebase
from app.services.movement_approval import MovementApproval
from app.services.oauth import OwnerOAuth
from app.services.payments import PaymentInput
from app.services.reconciliation import ReconciliationCommit, ReconciliationPreview
from app.services.transfers import TransferCreate


def _query_params(**values: object) -> dict[str, str]:
    """Serialize only explicitly named public arguments, omitting unset fields."""
    return {key: str(value) for key, value in values.items() if value is not None}


def install_mcp(api: FastAPI, settings: Settings, engine: Engine) -> None:
    oauth = OwnerOAuth(settings, engine)
    approval = MovementApproval(oauth)
    host = urlsplit(oauth.issuer).netloc
    server = FastMCP(
        "Pet Finance",
        instructions="Use Pet Finance como base financeira. Consulte contas, categorias e "
        "lançamentos antes de gravar. Identifique pagamentos pendentes antes de atualizá-los. "
        "Mantenha a mesma idempotency_key ao repetir uma inclusão. Não repita gravações no CloFin. "
        "Ajuste de Saldo não é consumo. Para parcelas importadas, use setup_installment para "
        "vincular lançamentos existentes ao plano sem duplicá-los. "
        "Pet Finance e a base oficial para consultas e lancamentos; backups externos "
        "sao somente copia de auditoria. Nunca gravar duplicado em planilhas. "
        "A projeção não inclui novos gastos variáveis.",
        stateless_http=True,
        json_response=True,
        token_verifier=oauth,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(oauth.issuer),
            resource_server_url=AnyHttpUrl(oauth.resource),
            required_scopes=["finance"],
            validate_token_resource=True,
        ),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host],
            allowed_origins=[oauth.issuer],
        ),
    )
    # The pinned MCP 1.x FastMCP wrapper lacks a public version= argument.
    # Set the underlying protocol server version to the installed Pet Finance release.
    plugin_version = package_version("pet-finance")
    server._mcp_server.version = plugin_version
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    meta = {"securitySchemes": [{"type": "oauth2", "scopes": ["finance"]}]}

    @server.tool(annotations=read, meta=meta)
    async def plugin_info() -> dict[str, Any]:
        """Consulte a versão do conector Pet Finance, sem ler ou modificar dados financeiros.

        A versão segue SemVer e corresponde à versão instalada do pacote pet-finance.
        Use para conferir compatibilidade antes de atualizar o conector.
        """
        return {
            "name": "Pet Finance",
            "version": plugin_version,
            "api_version": "v1",
            "versioning": "semver",
            "read_only": True,
        }

    async def rest(
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        # ASGI transport stays in-process. API_TOKEN is never sent to an external host.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url=oauth.issuer,
            headers={"Authorization": "Bearer " + settings.api_token},
        ) as client:
            response = await client.request(method, "/api/v1" + path, json=body, params=params)
        if response.is_error:
            raise ValueError(f"Pet Finance ({response.status_code}): {response.text}")
        return response.json()

    @server.tool(annotations=read, meta=meta)
    async def list_budgets(year: int, month: int) -> dict[str, Any]:
        """Consulte tetos por categoria, gastos, pendências, restante e alertas do mês.

        NEEDS_REVIEW indica ausência de evidência, não necessidade de gasto zero.
        O restante do orçamento não é saldo disponível; consulte a projeção de caixa.
        Cada categoria cobre lançamentos diretamente nela, sem somar filhos duas vezes.
        """
        result: dict[str, Any] = await rest(
            "GET", "/budgets", params={"year": str(year), "month": str(month)}
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def generate_budgets(body: BudgetGenerate) -> dict[str, Any]:
        """Calcule e cadastre tetos por histórico e obrigações, com prévia por padrão.

        preview=false aplica a autorização do usuário. Usa até três meses completos,
        separando férias identificadas, e protege compromissos registrados. Preserva tetos
        existentes e manuais; não aumenta limites por excesso de consumo. Sem histórico,
        sinaliza revisão. savings_target é meta, não transferência ou dinheiro recebido.
        Não confirma capacidade de gastar nem altera pagamentos.
        """
        result: dict[str, Any] = await rest(
            "POST", "/budgets/generate", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def set_budget(body: BudgetSet) -> dict[str, Any]:
        """Defina o teto mensal de uma categoria ativa, conforme pedido do usuário.

        Consulte IDs e orçamento antes. Alterações manuais são preservadas pela geração
        automática. Não transfere dinheiro nem muda lançamentos.
        """
        result: dict[str, Any] = await rest("POST", "/budgets/set", body.model_dump(mode="json"))
        return result

    @server.tool(annotations=write, meta=meta)
    async def set_savings_target(body: SavingsTargetSet) -> dict[str, Any]:
        """Atualize apenas a meta de reserva financeira.

        Não cria despesas, não gera tetos automáticos, não transfere fundos
        nem altera saldos de contas. Consulte list_budgets após gravar.
        """
        result: dict[str, Any] = await rest(
            "POST", "/budgets/savings-target", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_accounts(include_hidden: bool = False) -> dict[str, Any]:
        """Consulte contas visíveis; inclua reservas ocultas apenas a pedido explícito."""
        rows = await rest("GET", "/accounts")
        return {
            "items": rows
            if include_hidden
            else [row for row in rows if row.get("include_in_summary") is True]
        }

    @server.tool(annotations=write, meta=meta)
    async def create_account(body: AccountCreate) -> dict[str, Any]:
        """Crie uma conta no Pet Finance com saldo inicial e opção de excluir do resumo mensal.
        Confirme a posição real antes de gravar, sem registrar o saldo como receita."""
        result: dict[str, Any] = await rest("POST", "/accounts", body.model_dump(mode="json"))
        return result

    @server.tool(annotations=write, meta=meta)
    async def update_account(identity: UUID, body: AccountPatch) -> dict[str, Any]:
        """Renomeie ou altere a participação da conta no resumo mensal.
        Consulte list_accounts para evitar duplicação e conferir account_id."""
        result: dict[str, Any] = await rest(
            "PATCH", f"/accounts/{identity}", body.model_dump(mode="json", exclude_unset=True)
        )
        return result

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
        meta=meta,
    )
    async def request_movement_approval(
        body: TransferCreate | ReconciliationCommit,
    ) -> dict[str, Any]:
        """Gere um link de aprovação do titular para uma transferência ou conciliação.

        Apresente o link ao usuário e aguarde a aprovação no site do Pet Finance.
        A senha de conexão deve ser digitada somente no site. Nenhum lançamento é gravado
        por esta ferramenta. Após aprovação, envie approval_id e o mesmo corpo na gravação.
        """
        return await to_thread.run_sync(approval.request, body)

    @server.tool(annotations=write, meta=meta)
    async def create_transfer(
        body: TransferCreate, confirmed: bool = False, approval_id: str = ""
    ) -> dict[str, Any]:
        """Registre transferência já realizada, não execute PIX ou operação bancária.

        Consulte contas e mostre origem, destino, valor e data antes de pedir confirmação.
        Após approval_url ser aprovado no navegador, envie confirmed=true e approval_id.
        Reuse a chave em retries.
        Contas excluídas do resumo só devem ser mencionadas em consulta explícita.
        """
        if not confirmed:
            raise ValueError("Explicit user confirmation required")
        await to_thread.run_sync(approval.verify, approval_id, body)
        result: dict[str, Any] = await rest("POST", "/transfers", body.model_dump(mode="json"))
        return result

    @server.tool(annotations=read, meta=meta)
    async def reconciliation_preview(
        body: ReconciliationPreview, include_hidden: bool = False
    ) -> dict[str, Any]:
        """Compare saldo registrado com saldo bancário informado pelo usuário.

        Não altera dados. Não invente saldo bancário nem exponha reservas privadas
        em briefings. Mostre a diferença e peça confirmação antes de gravar.
        """
        result: dict[str, Any] = await rest(
            "POST",
            "/reconciliation/preview",
            body.model_dump(mode="json"),
            params={"include_hidden": include_hidden},
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def reconciliation_commit(
        body: ReconciliationCommit, confirmed: bool = False, approval_id: str = ""
    ) -> dict[str, Any]:
        """Aplique exclusivamente a prévia confirmada pelo usuário.

        Envie approval_id após aprovação no navegador. Preserve token, saldo esperado
        e chave de idempotência. Se houver conflito,
        solicite nova prévia e confirmação. Não use para ocultar gastos ou receitas.
        """
        if not confirmed:
            raise ValueError("Explicit user confirmation required")
        await to_thread.run_sync(approval.verify, approval_id, body)
        result: dict[str, Any] = await rest(
            "POST", "/reconciliation/commit", body.model_dump(mode="json")
        )
        return result

    async def visible_movements(
        kind: str, limit: int, offset: int, include_hidden: bool
    ) -> dict[str, Any]:
        return {
            "items": await rest(
                "GET",
                "/transactions",
                params={
                    "type": kind,
                    "limit": limit,
                    "offset": offset,
                    "include_hidden": include_hidden,
                },
            )
        }

    @server.tool(annotations=read, meta=meta)
    async def list_transfers(
        limit: int = 100, offset: int = 0, include_hidden: bool = False
    ) -> dict[str, Any]:
        """Consulte transferências. Inclua contas ocultas apenas a pedido explícito."""
        return await visible_movements("TRANSFER", limit, offset, include_hidden)

    @server.tool(annotations=read, meta=meta)
    async def list_reconciliations(
        limit: int = 100, offset: int = 0, include_hidden: bool = False
    ) -> dict[str, Any]:
        """Consulte ajustes. Inclua contas ocultas apenas a pedido explícito."""
        return await visible_movements("ADJUSTMENT", limit, offset, include_hidden)

    @server.tool(annotations=read, meta=meta)
    async def financial_rebase_preview(body: FinancialRebase) -> dict[str, Any]:
        """Prévia obrigatória da migração financeira: contas, saldos de corte,
        lançamentos e quantidade esperada de registros. Não modifica dados."""
        result: dict[str, Any] = await rest(
            "POST", "/finance/rebase/preview", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def financial_rebase_commit(body: FinancialRebase) -> dict[str, Any]:
        """Faça migração atômica e idempotente SOMENTE após backup e prévia validada.
        Arquiva histórico com consulta preservada; nunca apaga. Contas e saldos de
        corte não são receitas. Repetições com a mesma batch_key não duplicam."""
        result: dict[str, Any] = await rest(
            "POST", "/finance/rebase/commit", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_financial_rebases(include_hidden: bool = False) -> dict[str, Any]:
        """Consulte lotes de migração concluídos para auditoria."""
        if not include_hidden:
            raise ValueError("Full rebase history requires explicit include_hidden=true")
        return {"items": await rest("GET", "/finance/rebases")}

    @server.tool(annotations=read, meta=meta)
    async def list_categories() -> dict[str, Any]:
        """Consulte categorias. Use IDs existentes e ativos; não invente identificadores."""
        return {"items": await rest("GET", "/categories")}

    @server.tool(annotations=write, meta=meta)
    async def create_category(body: CategoryCreate) -> dict[str, Any]:
        """Crie uma categoria, opcionalmente vinculada a uma categoria pai existente.

        Consulte list_categories antes de criar para evitar nomes duplicados.
        Não modifica transações, pagamentos ou saldos.
        """
        result: dict[str, Any] = await rest("POST", "/categories", body.model_dump(mode="json"))
        return result

    @server.tool(annotations=write, meta=meta)
    async def update_category(identity: UUID, body: CategoryPatch) -> dict[str, Any]:
        """Renomeie, reclassifique ou reorganize uma categoria existente.

        Consulte list_categories e use IDs existentes. parent_id muda a categoria pai;
        null move para a raiz. Ciclos são bloqueados. A movimentação preserva IDs,
        lançamentos, saldos e histórico; valide impacto em orçamentos e dashboards.
        """
        result: dict[str, Any] = await rest(
            "PATCH", f"/categories/{identity}", body.model_dump(mode="json", exclude_unset=True)
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_tags() -> dict[str, Any]:
        """Consulte tags existentes, incluindo Férias 2026, antes de usar seus IDs."""
        return {"items": await rest("GET", "/tags")}

    @server.tool(annotations=read, meta=meta)
    async def list_transactions(
        start_date: date | None = None,
        end_date: date | None = None,
        search: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
        archive_mode: str = "active",
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Localize lançamentos por período, descrição ou status, com paginação.

        Busque a conta pendente antes de marcar um pagamento, evitando criar outro gasto.
        archive_mode=active (padrao), archived (historico) ou all (auditoria).
        """
        if archive_mode not in {"active", "archived", "all"}:
            raise ValueError("archive_mode must be active, archived or all")
        params = _query_params(
            start_date=start_date,
            end_date=end_date,
            search=search,
            status=status,
            limit=limit,
            offset=offset,
            archive_mode=archive_mode,
            include_hidden=include_hidden,
        )
        return {"items": await rest("GET", "/transactions", params=params)}

    @server.tool(annotations=read, meta=meta)
    async def financial_audit_snapshot(include_hidden: bool = False) -> dict[str, Any]:
        """Capture todas as contas, saldos, lançamentos e histórico em uma transação.

        Retorna contagens e assinaturas SHA-256, sem transferir milhares de
        lançamentos. Guarde o resultado antes de um deploy autorizado.
        Use include_hidden=true apenas se solicitado para auditoria integral.
        """
        if not include_hidden:
            raise ValueError("A complete audit requires explicit include_hidden=true")
        result: dict[str, Any] = await rest("GET", "/audit/financial-snapshot")
        return result

    @server.tool(annotations=read, meta=meta)
    async def compare_financial_audit(
        baseline: dict[str, Any], include_hidden: bool = False
    ) -> dict[str, Any]:
        """Compare um snapshot confiável pré-deploy com os dados atuais.

        Qualquer divergência exige revisão, inclusive mudanças legítimas
        durante o deploy. A comparação nunca altera dados financeiros.
        Use include_hidden=true apenas se autorizado para auditoria integral.
        """
        if not include_hidden:
            raise ValueError("A complete audit requires explicit include_hidden=true")
        result: dict[str, Any] = await rest(
            "POST", "/audit/financial-snapshot/compare", {"baseline": baseline}
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def data_quality_dashboard(
        limit: int = 100, include_hidden: bool = False
    ) -> dict[str, Any]:
        """Consulte alertas de integridade financeira, sem alterar nenhum registro.

        Retorna estado geral OK, REVIEW ou CRITICAL, diferenças de saldo por conta,
        grupos de despesas potencialmente duplicadas e divergências entre regras e
        ocorrências PENDING de recorrência. Alertas são diagnósticos, não confirmação
        de fraude ou erro; não corrija automaticamente. O total de achados pode ser
        maior que a amostra retornada. Use limit entre 1 e 500.
        """
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        result: dict[str, Any] = await rest(
            "GET",
            "/dashboard/data-quality",
            params={"limit": limit, "include_hidden": include_hidden},
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def financial_quality_dashboard(
        year: int,
        month: int,
        as_of: date | None = None,
        limit: int = 100,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Consulte integridade e riscos financeiros sem modificar registros.

        Distingue divergências contábeis de saldos negativos e insuficiência
        projetada por envelope. Candidatos a duplicidade exigem revisão humana.
        Receita futura não constitui dinheiro disponível; nenhum alerta
        autoriza pagamentos, transferências ou alterações.
        """
        if not 2000 <= year <= 2100:
            raise ValueError("year must be between 2000 and 2100")
        if not 1 <= month <= 12:
            raise ValueError("month must be between 1 and 12")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        result: dict[str, Any] = await rest(
            "GET",
            "/dashboard/financial-quality",
            params=_query_params(
                year=year, month=month, as_of=as_of, limit=limit, include_hidden=include_hidden
            ),
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def monthly_dashboard(
        year: int,
        month: int,
        as_of: date | None = None,
        safety_margin: str = "0",
    ) -> dict[str, Any]:
        """Dashboard mensal com compromissos, orçamento, plano de recuperação e comparação.

        recurring_radar mostra custo de recorrências/assinaturas, categorias em crescimento
        e parcelas com término planejado nos próximos seis meses, inclusive migradas PAR.
        Não presumir assinatura sem uso nem quitação; economia após cancelamento depende
        da decisão do usuário e contrato. Histórico insuficiente não confirma tendência.
        category_comparison contém todas as categorias de despesa dos últimos três meses.
        Exiba paid_net por mês, identificando o atual como parcial. A variação usa o mesmo
        intervalo de dias (matched_period_net), não compare mês parcial com mês inteiro
        para afirmar economia. SEM_BASE_COMPARAVEL indica evidência insuficiente.
        Férias permanecem no consumo real, separadas em extraordinary_net. Gasto menor
        não prova poupança; preserve datas reais e não some categorias pai/filhas novamente.
        income_reconciliation separa dinheiro recebido, receitas pendentes e previsões
        sem lançamento. monthly_planning reserva compromissos, orçamento restante,
        meta e margem sem somar receitas futuras ao caixa disponível. Nenhuma dessas
        projeções registra transações ou comprova conciliação bancária.
        envelope_projections mostra saldo registrado por conta, obrigações conhecidas,
        transferências pendentes e recebimentos estimados separados. Não confundir
        o saldo projetado por conta com um limite de gasto: orçamento por categoria,
        parcelas ainda não registradas e meta de reserva não são rateados ali.
        recurring_income_checks explicita recebimentos parciais e a diferença
        não registrada sem transformar essa diferença em receita pendente.
        envelope_allocation_preview simula transferências sugeridas da Carteira
        para cobrir lacunas em Essenciais e Não Essenciais: um cenário limitado
        ao dinheiro registrado e outro condicional a entradas futuras.
        Ambos são apenas revisão; nunca execute transferências automaticamente.
        post_salary_envelope_alerts destaca lacunas ainda sem cobertura nos envelopes
        e separa salário pendente, parcialmente registrado e registrado. Um lançamento
        POSTED vinculado à recorrência de salário não comprova depósito bancário.
        Alertas são somente leitura; qualquer redistribuição exige autorização.
        """
        params = _query_params(year=year, month=month, as_of=as_of, safety_margin=safety_margin)
        result: dict[str, Any] = await rest("GET", "/dashboard/monthly", params=params)
        return result

    @server.tool(annotations=read, meta=meta)
    async def monthly_agenda(year: int, month: int, as_of: date | None = None) -> dict[str, Any]:
        """Lista mensal de despesas pagas, pendentes e atrasadas, com recorrentes e parcelas.

        Use summary para uma visão curta e items para a lista completa com data e status.
        Inclui atrasos registrados de meses anteriores. recorded=false identifica uma estimativa
        sem lançamento: não a apresente como conta já registrada ou paga. Consulte
        missing_forecasts para auditoria. Não grava previsões nem confirma pagamentos.
        Datas dos registros são transaction_date; não invente vencimentos ou datas de pagamento.
        """
        params = _query_params(year=year, month=month, as_of=as_of)
        result: dict[str, Any] = await rest("GET", "/dashboard/agenda", params=params)
        return result

    @server.tool(annotations=read, meta=meta)
    async def daily_cashflow(as_of: date | None = None, safety_margin: str = "0") -> dict[str, Any]:
        """Projeção de saldo dia a dia até o fim do mês, com menor saldo e primeira data negativa.

        Receitas PENDING são estimativas, não dinheiro recebido. Pendências anteriores ao dia
        são consideradas no dia consultado. A projeção não inclui novos gastos variáveis,
        não confirma saldo bancário e não garante limite de gasto.
        """
        params = _query_params(as_of=as_of, safety_margin=safety_margin)
        result: dict[str, Any] = await rest("GET", "/dashboard/cashflow", params=params)
        return result

    @server.tool(annotations=read, meta=meta)
    async def recovery_plan(
        safety_margin: str = "0", estimated_bank_charges: str | None = None
    ) -> dict[str, Any]:
        """Plano para sair do negativo com datas, receitas, obrigações e cortes sugeridos.

        Não altera limites, pagamentos ou saldo. Juros desconhecidos ficam sinalizados;
        estimated_bank_charges é somente uma estimativa informada, não taxa inferida.
        Mostre data condicionada de recuperação com orçamento variável, compromissos
        preservados, redução necessária e quando a meta pode caber após receber as entradas.
        Não apresente previsão como quitação ou transferência de poupança. Data nula
        significa que o cenário não demonstrou recuperação até o fim do mês.
        """
        params = _query_params(
            safety_margin=safety_margin, estimated_bank_charges=estimated_bank_charges
        )
        result: dict[str, Any] = await rest("GET", "/dashboard/recovery-plan", params=params)
        return result

    @server.tool(annotations=read, meta=meta)
    async def check_purchase(
        amount: str, category_id: UUID | None = None, safety_margin: str = "0"
    ) -> dict[str, Any]:
        """Simule se uma compra paga hoje cabe no caixa, categoria e meta de poupança.

        Consulte a categoria ativa antes. Não registra a compra. Receitas previstas não
        são saldo hoje. NAO_RECOMENDADO indica caixa ou orçamento insuficiente; REVISAR
        indica categoria sem limite validado; CABE_NO_CENARIO é estimativa condicionada,
        não garantia bancária. Informe saldo após compra, motivos e próximos compromissos.
        A margem padrão zero não é uma reserva; respeite a margem indicada pelo usuário.
        """
        params = _query_params(amount=amount, category_id=category_id, safety_margin=safety_margin)
        result: dict[str, Any] = await rest("GET", "/dashboard/purchase-check", params=params)
        return result

    @server.tool(annotations=write, meta=meta)
    async def setup_installment(body: InstallmentSetup) -> dict[str, Any]:
        """Vincule parcelas existentes a um plano, com prévia por padrão, sem gerar lançamentos.

        Consulte todo o histórico e confirme os números a partir das descrições/notas.
        links associa cada transaction_id ao número original. first_installment_date é a
        data planejada da parcela 1; first_tracked_number limita o histórico comprovado.
        Não invente parcelas antigas. Preserve os valores reais, cancelamentos e pagamentos
        antecipados. Se não houver evidência suficiente para o calendário, esclareça primeiro.
        preview=false aplica a configuração confirmada; repetir não cria outro plano.
        """
        result: dict[str, Any] = await rest(
            "POST", "/installments/setup", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_recurring_and_installments(include_hidden: bool = False) -> dict[str, Any]:
        """Consulte regras e planos. Parcelas migradas do CloFin estão também em transactions."""
        params = {"include_hidden": include_hidden}
        return {
            "recurrences": await rest("GET", "/recurrences", params=params),
            "installments": await rest("GET", "/installments", params=params),
        }

    @server.tool(annotations=write, meta=meta)
    async def setup_recurrence(body: RecurrenceSetup) -> dict[str, Any]:
        """Configure recorrência mensal ou anual vinculando lançamentos existentes confirmados.

        Consulte lançamentos primeiro. Vincule apenas a mesma obrigação, um por mês de ocorrência;
        para YEARLY informe month_of_year e vincule somente o mês de renovação;
        preserve datas/valores pagos. Não inclua parcelamentos. Respeite limites de continuidade
        confirmados pelo usuário. Repetir o mesmo corpo não cria outra regra.
        """
        result: dict[str, Any] = await rest(
            "POST", "/recurrences/setup", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def update_recurrence(identity: UUID, body: RecurrencePatch) -> dict[str, Any]:
        """Edite a regra existente após consultar list_recurring_and_installments.

        Use end_date para a continuidade confirmada e active=false para cancelar a regra.
        Preserva IDs, vínculos e lançamentos existentes; não cancela previsões já registradas.
        Valores e account_id alterados valem para gerações futuras; ocorrências existentes
        devem ser editadas explicitamente ou pela operação de reatribuição em lote.
        Não crie outra regra para prorrogar. Não inclua parcelamentos.
        """
        result: dict[str, Any] = await rest(
            "PATCH", f"/recurrences/{identity}", body.model_dump(mode="json", exclude_unset=True)
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def generate_recurrence(identity: UUID, body: RecurrenceGenerate) -> dict[str, Any]:
        """Gere previsões PENDING no período confirmado, no máximo 366 dias.

        Meses já vinculados são preservados, inclusive pagamentos antecipados e cancelamentos.
        A geração é idempotente; não confirma pagamentos nem executa agendamento por si só.
        """
        result: dict[str, Any] = await rest(
            "POST", f"/recurrences/{identity}/generate", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def cancel_recurrence(identity: UUID, body: RecurrenceCancel) -> dict[str, Any]:
        """Cancele uma recorrência a partir da data indicada, com prévia por padrão.

        Consulte regras antes. preview=true mostra pendências e alterações sem gravar.
        Após o usuário confirmar o cancelamento concreto, use preview=false com a mesma data.
        Cancela apenas PENDING vinculados desde a data; preserva pagos, atrasos anteriores,
        IDs e auditoria. Não usar para parcelamentos. A regra termina antes da data indicada.
        """
        result: dict[str, Any] = await rest(
            "POST", f"/recurrences/{identity}/cancel", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_merchants(limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """Consulte estabelecimentos cadastrados e categorias habituais, com paginação."""
        return {"items": await rest("GET", "/merchants", params={"limit": limit, "offset": offset})}

    @server.tool(annotations=read, meta=meta)
    async def resolve_merchant(raw_name: str) -> dict[str, Any]:
        """Localize o nome do cartão/Pix por alias cadastrado, sem adivinhar por similaridade.

        Categoria habitual é sugestão: o produto comprado pode exigir outra categoria.
        Sem correspondência, pesquise apenas nome e cidade ou pergunte ao usuário.
        Nunca deduza o vendedor a partir de uma intermediadora genérica.
        """
        result: dict[str, Any] = await rest(
            "GET", "/merchants/resolve", params={"raw_name": raw_name}
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def setup_merchant(body: MerchantSetup) -> dict[str, Any]:
        """Cadastre nome conhecido e aliases confirmados do cartão/Pix.

        Consulte resolve_merchant e categorias primeiro. Repetição não duplica o cadastro.
        Não cadastre intermediadoras genéricas como aliases de um único vendedor.
        Não altera lançamentos antigos; novos gastos podem usar merchant_id retornado.
        """
        result: dict[str, Any] = await rest(
            "POST", "/merchants/setup", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def update_merchant(identity: UUID, body: MerchantPatch) -> dict[str, Any]:
        """Altere a categoria habitual confirmada; lançamentos antigos permanecem iguais."""
        result: dict[str, Any] = await rest(
            "PATCH", f"/merchants/{identity}", body.model_dump(mode="json", exclude_unset=True)
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def learn_merchant_from_transaction(
        identity: UUID, body: MerchantLearn
    ) -> dict[str, Any]:
        """Salve estabelecimento e aliases confirmados com categoria de gasto identificado.

        Só use após confirmação do usuário de nome, categoria habitual e aliases.
        Compras ambíguas exigem esclarecimento; categoria explícita do produto prevalece.
        Não recategoriza nem modifica lançamentos antigos. Retry não duplica cadastro.
        """
        result: dict[str, Any] = await rest(
            "POST", f"/merchants/learn/{identity}", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def settle_transaction(identity: UUID, body: PaymentInput) -> dict[str, Any]:
        """Pague/receba parte ou todo o saldo pendente em uma única operação atômica.

        Consulte a obrigação antes. amount é o valor pago agora, não o total acumulado.
        Reuse idempotency_key nas tentativas; preserva restante, data prevista e vínculo.
        Não altera valor mensal da regra nem confirma datas futuras.
        """
        result: dict[str, Any] = await rest(
            "POST", f"/transactions/{identity}/settle", body.model_dump(mode="json")
        )
        return result

    @server.tool(annotations=read, meta=meta)
    async def list_transaction_history(
        identity: UUID | None = None,
        since: date | None = None,
        until: date | None = None,
        limit: int = 100,
        offset: int = 0,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Consulte histórico antes/depois, paginado, sem alterar dados.

        Datas filtram alterações no horário de São Paulo, não vencimentos.
        Importações antigas podem não ter o histórico anterior completo.
        """
        params = _query_params(limit=limit, offset=offset, include_hidden=include_hidden)
        for key, value in {"identity": identity, "since": since, "until": until}.items():
            if value is not None:
                params[key] = str(value)
        result: dict[str, Any] = await rest("GET", "/transactions/history", params=params)
        return result

    @server.tool(annotations=write, meta=meta)
    async def create_transaction(body: TransactionCreate) -> dict[str, Any]:
        """Registre receita ou despesa solicitada pelo usuário, com categoria e conta verificadas.

        Reuse idempotency_key em tentativas da mesma operação. Se houver aviso de duplicidade,
        consulte o candidato e esclareça com o usuário. Não use force.
        Para estabelecimento confirmado, informe merchant_id obtido por resolve_merchant.
        Em despesas sem category_id usa a categoria habitual ativa; category_id explícito
        prevalece quando o produto comprado exige outra classificação.
        """
        if body.force:
            raise ValueError("MCP does not permit bypassing duplicate checks")
        payload = body.model_copy(update={"source": "CHATGPT"}).model_dump(mode="json")
        result: dict[str, Any] = await rest("POST", "/transactions", payload)
        return result

    @server.tool(annotations=write, meta=meta)
    async def update_transaction(identity: UUID, body: TransactionPatch) -> dict[str, Any]:
        """Atualize o lançamento identificado pelo usuário. POSTED significa pago/recebido.

        Para pagar uma conta existente, consulte o lançamento e atualize status, valor real
        e transaction_date. account_id permite corrigir a conta de uma despesa existente,
        inclusive junto com o pagamento, atomicamente. Consulte os saldos antes e depois.
        Repetir o mesmo PATCH é inócuo; não crie outra transação para o mesmo pagamento.
        """
        result: dict[str, Any] = await rest(
            "PATCH", f"/transactions/{identity}", body.model_dump(mode="json", exclude_unset=True)
        )
        return result

    @server.tool(annotations=write, meta=meta)
    async def reassign_pending_transaction_account(
        identity: UUID, body: TransactionAccountReassign
    ) -> dict[str, Any]:
        """Corrija a conta/envelope de despesa PENDING sem duplicar nem mudar saldo.

        Consulte conta e transacao antes. Use preview=true para auditar IDs afetados;
        depois preview=false para aplicar. Para transacao com recorrencia, informe
        apply_to_recurrence=true: altera a regra e ocorrencias pendentes futuras
        a partir da data selecionada. Historico pago e cancelado fica intacto.
        Nunca use para transferencias bancarias ou despesas pagas.
        """
        result: dict[str, Any] = await rest(
            "POST",
            f"/transactions/{identity}/reassign-account",
            body.model_dump(mode="json"),
        )
        return result

    app = server.streamable_http_app()
    api.include_router(oauth.router())
    api.include_router(approval.router())
    api.mount("/", app)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        async with server.session_manager.run():
            yield
        engine.dispose()

    api.router.lifespan_context = lifespan
