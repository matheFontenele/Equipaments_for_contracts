import streamlit as st
import numpy as np
from utils.text_processing import normalizar, limpar_filtro, slugify_key
from services.dictionary_service import (
    obter_itens_do_contrato,
    obter_itens_hospedeiros_do_contrato,
    numero_do_contrato,
    aplicar_automacao_no_dataframe,
)
from services.locking_service import obter_ids_travados, travar_grupo
from services.rules_engine import MotorDeRegras, resumo_kits


def _flag_sim_serie(serie):
    """True onde a célula indica "Sim"/True (checkbox ou texto)."""
    return serie.map(
        lambda v: v is True
        or (isinstance(v, str) and v.strip().upper() in ("SIM", "S", "TRUE", "1", "YES"))
    )

def renderizar_aba_organizacao(nome_memoria, configuracao_colunas_base, opcoes_contratos):
    df_aba_atual = st.session_state[nome_memoria]
    # Snapshot do estado antes das edições desta execução: permite detectar
    # quando o usuário muda IS_EXTRA_KIT/IS_AVULSO para "Não" (o item de
    # contrato deve ser apagado) e quando marca IS_AVULSO (contrato e item
    # são apagados; sobra só o cliente).
    df_estado_anterior = df_aba_atual.copy()
    qtd_travados = len(obter_ids_travados(nome_memoria))

    if qtd_travados > 0:
        st.info(f"🔒 {qtd_travados} equipamento(s) já travado(s) — veja a aba 'Itens Travados'.")

    if df_aba_atual.empty:
        st.success("✅ Nenhum item pendente de edição nesta organização.")
        return

    # Painel de Filtros de pesquisa rápida
    chave_filtro = f"filtro_{nome_memoria}"
    col_filtro, col_limpar = st.columns([5, 1])
    with col_filtro:
        termo_busca = st.text_input("🔍 Filtrar por cliente (nome, ID ou tombo)", key=chave_filtro, placeholder="Digite parte do nome, ID do cliente ou tombo...")
    with col_limpar:
        st.markdown("<div style='height: 1.7em'></div>", unsafe_allow_html=True)
        st.button("🧹 Limpar", key=f"btn_limpar_{nome_memoria}", width="stretch", on_click=limpar_filtro, args=(chave_filtro,))

    if termo_busca:
        termo_norm = normalizar(termo_busca)
        mask_filtro = (
            df_aba_atual['CLIENTE_NOME'].apply(normalizar).str.contains(termo_norm, na=False, regex=False) |
            df_aba_atual['CLIENTE_ID'].astype(str).str.contains(termo_busca, na=False, regex=False) |
            df_aba_atual['TOMBO'].astype(str).str.contains(termo_busca, na=False, regex=False)
        )
        df_visivel = df_aba_atual[mask_filtro]
    else:
        df_visivel = df_aba_atual

    if df_visivel.empty:
        st.warning("Nenhum equipamento encontrado para este filtro.")
        return

    # ----------------------------------------------------------------
    # 🔍 LISTAGEM (kits continuam no grupo do próprio contrato)
    # ----------------------------------------------------------------
    if termo_busca and not df_visivel.empty:
        st.caption(f"🔎 Mostrando {len(df_visivel)} equipamento(s) para o filtro '{termo_busca}'.")

    # ----------------------------------------------------------------
    # AGRUPAMENTO E RENDERIZAÇÃO DA LISTAGEM PADRÃO
    # ----------------------------------------------------------------
    partes_editadas = []
    algo_mudou = False

    if not df_visivel.empty:
        df_visivel = df_visivel.copy()
        SEM_CONTRATO = "🔓 (SEM CONTRATO DEFINIDO)"
        contratos_agrupados = df_visivel['CONTRATO'].replace(r'^\s*$', np.nan, regex=True)
        df_visivel['_GRUPO_CONTRATO'] = contratos_agrupados.fillna(SEM_CONTRATO)

        grupos_ordenados = sorted(df_visivel['_GRUPO_CONTRATO'].unique().tolist(), key=lambda g: (g == SEM_CONTRATO, g))

        for grupo in grupos_ordenados:
            df_grupo = df_visivel[df_visivel['_GRUPO_CONTRATO'] == grupo].drop(columns=['_GRUPO_CONTRATO'])
            
            # Contrato real do grupo (quando todas as linhas já validadas
            # apontam para a mesma variante). Nomes homônimos de municípios
            # diferentes ficam com id_grupo None.
            id_grupo = None
            if grupo != SEM_CONTRATO:
                ids_grupo = set()
                if "CONTRACT_ID" in df_grupo.columns:
                    ids_grupo = {
                        valor for valor in df_grupo["CONTRACT_ID"].tolist()
                        if valor is not None and valor == valor
                    }
                id_grupo = next(iter(ids_grupo)) if len(ids_grupo) == 1 else None

            # Adicionamos a opção vazia ("") no dropdown dos itens. Com a
            # variante resolvida, lista só os itens daquele contrato real.
            opcoes_item_grupo = (
                [""] if grupo == SEM_CONTRATO
                else [""] + obter_itens_do_contrato(nome_memoria, grupo, contract_id=id_grupo)
            )
            # A6: quando o grupo tem kits, o dropdown passa a listar SOMENTE
            # itens hospedeiros (types.is_kit = 0) — o item de um kit é o
            # hospedeiro. Grupos sem kit mantêm a lista completa.
            tem_kit = (
                _flag_sim_serie(df_grupo["IS_EXTRA_KIT"]).any()
                if "IS_EXTRA_KIT" in df_grupo.columns
                else False
            )
            if tem_kit and grupo != SEM_CONTRATO:
                opcoes_item_grupo = [""] + obter_itens_hospedeiros_do_contrato(
                    nome_memoria, grupo, contract_id=id_grupo
                )
            if grupo == SEM_CONTRATO:
                titulo_grupo = SEM_CONTRATO
            else:
                numero_grupo = numero_do_contrato(
                    nome_memoria, grupo, contract_id=id_grupo
                )
                titulo_grupo = f"📄 {numero_grupo} - {grupo}" if numero_grupo else f"📄 {grupo}"

            with st.expander(f"{titulo_grupo}  —  {len(df_grupo)} equipamento(s)", expanded=True):
                # KIT_STATUS é exibido como selo (somente leitura) para as linhas
                # de kit; as demais colunas de kit ficam ocultas na tabela.
                config_grupo = dict(configuracao_colunas_base)
                config_grupo["ITEM_DO_CONTRATO"] = st.column_config.SelectboxColumn(
                    "ITEM_DO_CONTRATO", options=opcoes_item_grupo
                )

                df_editado_grupo = st.data_editor(df_grupo, key=f"editor_{nome_memoria}_{slugify_key(grupo)}", num_rows="fixed", width="stretch", column_config=config_grupo)

                if not df_editado_grupo.equals(df_grupo):
                    algo_mudou = True

                partes_editadas.append(df_editado_grupo)

                # ------------------------------------------------------------
                # BOTÕES DE AÇÃO
                # ------------------------------------------------------------
                incompletos = df_editado_grupo["ITEM_DO_CONTRATO"].isna().sum()
                pode_travar = len(df_editado_grupo) > 0

                # Descobre se a tabela atual sofreu edição manual do usuário
                houve_edicao_manual = not df_editado_grupo.equals(df_grupo)

                col_btn_ia, col_btn_limpar, col_btn_atualizar, col_btn_lock, col_msg = st.columns([1.2, 1.2, 1.2, 1.5, 2.0])
                
                with col_btn_ia:
                    if incompletos > 0:
                        clicou_ia = st.button("🪄 Auto-Preencher", key=f"ia_{nome_memoria}_{slugify_key(grupo)}", width="stretch")
                    else:
                        clicou_ia = False

                with col_btn_limpar:
                    clicou_limpar = st.button("🧹 Limpar", key=f"limpar_{nome_memoria}_{slugify_key(grupo)}", width="stretch")

                with col_btn_atualizar:
                    # O botão "Acende" (primary) chamando a atenção do usuário se ele editar algo
                    tipo_btn = "primary" if houve_edicao_manual else "secondary"
                    clicou_atualizar = st.button("💾 Atualizar", key=f"atualizar_{nome_memoria}_{slugify_key(grupo)}", width="stretch", disabled=not houve_edicao_manual, type=tipo_btn)

                with col_btn_lock:
                    clicou_travar = st.button("🔒 Salvar e Travar", key=f"lock_{nome_memoria}_{slugify_key(grupo)}", disabled=not pode_travar, type="primary", width="stretch")
                    
                with col_msg:
                    if grupo == SEM_CONTRATO:
                        st.caption("ℹ️ Grupo sem contrato.")
                    elif incompletos > 0:
                        st.caption(f"ℹ️ {incompletos} equipamento(s) sem ITEM_DO_CONTRATO.")
                    else:
                        st.caption("✅ Grupo completo")

                # ------------------------------------------------------------
                # AÇÕES DOS BOTÕES
                # ------------------------------------------------------------
                if clicou_ia:
                    # Só vale a pena rodar o motor nas linhas incompletas:
                    # as já preenchidas (contrato E item) voltam inalteradas e
                    # dominam o tempo em grupos grandes.
                    vazio_contrato = df_editado_grupo["CONTRATO"].isna() | (
                        df_editado_grupo["CONTRATO"].astype(str).str.strip() == ""
                    )
                    vazio_item = df_editado_grupo["ITEM_DO_CONTRATO"].isna() | (
                        df_editado_grupo["ITEM_DO_CONTRATO"].astype(str).str.strip() == ""
                    )
                    indices_para_preencher = df_editado_grupo.index[vazio_contrato | vazio_item]

                    if len(indices_para_preencher) > 0:
                        with st.spinner(
                            f"🤖 Preenchendo {len(indices_para_preencher)} equipamento(s)..."
                        ):
                            motor = MotorDeRegras(
                                opcoes_contratos,
                                st.session_state["dict_mestre"].get(nome_memoria, {}),
                            )
                            novas_colunas = motor.processar_dataframe(
                                df_editado_grupo, indices_para_preencher
                            )
                            df_editado_grupo.loc[indices_para_preencher, "CONTRATO"] = novas_colunas["CONTRATO"].values
                            df_editado_grupo.loc[indices_para_preencher, "ITEM_DO_CONTRATO"] = novas_colunas["ITEM_DO_CONTRATO"].values
                            # A5: propaga as colunas de kit devolvidas pelo motor.
                            for col in ("IS_EXTRA_KIT", "KIT_PARENT_CONTRACT_ITEM_ID",
                                        "KIT_TYPE_ID", "KIT_STATUS"):
                                if col not in df_editado_grupo.columns:
                                    df_editado_grupo[col] = None
                                if col in novas_colunas.columns:
                                    df_editado_grupo.loc[indices_para_preencher, col] = novas_colunas[col].values

                    # Atualiza diretamente via IA
                    df_aba_atual.loc[df_editado_grupo.index, df_editado_grupo.columns] = df_editado_grupo
                    st.session_state[nome_memoria] = aplicar_automacao_no_dataframe(
                        df_aba_atual, nome_memoria, df_anterior=df_estado_anterior
                    )
                    st.rerun()

                if clicou_limpar:
                    df_aba_atual.loc[df_editado_grupo.index, ['CONTRATO', 'ITEM_DO_CONTRATO', 'CONTRACT_ID', 'CONTRACT_ITEM_ID']] = None
                    st.session_state[nome_memoria] = aplicar_automacao_no_dataframe(
                        df_aba_atual, nome_memoria, df_anterior=df_estado_anterior
                    )
                    st.rerun()

                if clicou_atualizar:
                    # Salva APENAS as modificações manuais deste contrato no banco de memória
                    df_aba_atual.loc[df_editado_grupo.index, df_editado_grupo.columns] = df_editado_grupo
                    st.session_state[nome_memoria] = aplicar_automacao_no_dataframe(
                        df_aba_atual, nome_memoria, df_anterior=df_estado_anterior
                    )
                    st.rerun()

                if clicou_travar:
                    if houve_edicao_manual:
                        df_aba_atual.loc[df_editado_grupo.index, df_editado_grupo.columns] = df_editado_grupo
                        st.session_state[nome_memoria] = aplicar_automacao_no_dataframe(
                            df_aba_atual, nome_memoria, df_anterior=df_estado_anterior
                        )
                        # Trava o que ficou válido após as regras (IDs e flags),
                        # não o rascunho cru do editor.
                        df_editado_grupo = st.session_state[nome_memoria].loc[df_editado_grupo.index]
                        
                    # Depois das regras o contrato pode ter sido limpo (avulso):
                    # separa por contrato atual para o nome do Parquet refletir
                    # o que está gravado.
                    contratos_lock = (
                        df_editado_grupo["CONTRATO"]
                        .replace(r"^\s*$", np.nan, regex=True)
                        .fillna("SEM CONTRATO")
                    )
                    qtd_travada = 0
                    for contrato_lock, indices_lock in contratos_lock.groupby(
                        contratos_lock
                    ).groups.items():
                        qtd_travada += travar_grupo(
                            nome_memoria,
                            contrato_lock,
                            df_editado_grupo.loc[indices_lock],
                        )
                    
                    # A7: relatório de kits (status + motivo + tombos afetados).
                    resumo = resumo_kits(df_editado_grupo)
                    report_lines = [
                        f"Relatório de Kits — {nome_memoria}",
                        f"Total de kits: {resumo['total_kits']}  |  travados: {qtd_travada}",
                        "",
                        "Por KIT_STATUS:",
                    ]
                    for status, count in sorted(resumo["por_status"].items()):
                        report_lines.append(f"  {status}: {count}")
                    report_lines.append("")
                    report_lines.append("Por motivo:")
                    for motivo, count in resumo["por_motivo"].items():
                        report_lines.append(f"  {motivo}: {count}")
                    report_lines.append("")
                    report_lines.append("Tombos de kit:")
                    for t in resumo["tombos"]:
                        report_lines.append(f"  - {t}")

                    st.info("\n".join(report_lines))
                    
                    st.success(f"🔒 {qtd_travada} equipamento(s) travado(s) e salvos em Parquet!")
                    st.rerun()

    # Ação em lote da organização: consolida as edições dos grupos, atualiza
    # os IDs oficiais e trava todos os equipamentos pendentes.
    st.divider()
    total_pendente = len(df_aba_atual)
    if st.button(
        f"🔒 Salvar e Travar todos os {total_pendente} itens desta organização",
        key=f"lock_todos_{nome_memoria}",
        type="primary",
        width="stretch",
        disabled=total_pendente == 0,
        help="Salva os ajustes feitos nesta página e trava todos os equipamentos pendentes da organização, inclusive os fora do filtro atual.",
    ):
        df_para_travar = df_aba_atual.copy()
        for df_editado in partes_editadas:
            colunas_validas = [col for col in df_editado.columns if col in df_para_travar.columns]
            if colunas_validas:
                df_para_travar.loc[df_editado.index, colunas_validas] = df_editado[colunas_validas]

        df_para_travar = aplicar_automacao_no_dataframe(
            df_para_travar, nome_memoria, df_anterior=df_estado_anterior
        )
        st.session_state[nome_memoria] = df_para_travar

        total_travado = 0
        contratos = df_para_travar["CONTRATO"].replace(r"^\s*$", np.nan, regex=True).fillna("SEM CONTRATO")
        for contrato, indices in contratos.groupby(contratos).groups.items():
            df_grupo_travar = df_para_travar.loc[indices].copy()
            total_travado += travar_grupo(nome_memoria, contrato, df_grupo_travar)

        st.success(f"🔒 {total_travado} equipamento(s) salvos e travados em {nome_memoria}.")
        st.rerun()
