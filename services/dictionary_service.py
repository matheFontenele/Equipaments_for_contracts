import pandas as pd
import numpy as np
import streamlit as st

from utils.text_processing import (
    normalizar,
    valor_seguro_para_texto,
    tokens_municipio,
    MAPPINGS,
    aba_da_organizacao,
)
from core.database import RELATORIO_BANCO_PATH, buscar_dados_por_orgao
from services.locking_service import remover_itens_travados

def construir_dicionario_mestre(df_banco, aba=None):
    """Monta o dicionário contrato → itens.

    Com ``aba`` definida, considera apenas os contratos da empresa daquela aba
    (``contracts.organization_id``). Contratos cujo órgão não pertence a nenhum
    MAPPING continuam valendo para todas as abas, para não sumirem do sistema.
    """
    dict_map = {}
    if df_banco is None or df_banco.empty:
        return dict_map

    if aba is not None and "contract_organization_id" in df_banco.columns:
        abas_do_contrato = df_banco["contract_organization_id"].map(aba_da_organizacao)
        df_banco = df_banco[(abas_do_contrato == aba) | abas_do_contrato.isna()]

    for _, row in df_banco.iterrows():
        # Dados do Contrato
        contrato_id = row.get('contract_id')
        contrato_nome = str(row.get('contract_name', '')).strip().upper()
        
        # Dados do Item
        item_id = row.get('contract_item_id')
        item_nome = str(row.get('contract_item_alias', '')).strip()

        if pd.isna(contrato_nome) or contrato_nome == "":
            continue
            
        c_norm = normalizar(contrato_nome)
        
        # 1. Cria o nó do Contrato se não existir
        if c_norm not in dict_map:
            dict_map[c_norm] = {
                "id": contrato_id,
                "numero": valor_seguro_para_texto(row.get("contract_number")),
                "nome_original": contrato_nome,
                "municipios": set(),
                "itens": {},
                # Contratos homônimos (mesmo nome, clientes/municípios
                # diferentes) caem na mesma chave. Cada contrato real fica
                # aqui com seus próprios id, número, municípios e itens.
                "variantes": {},
            }

        node = dict_map[c_norm]
        municipios_contrato = tokens_municipio(row.get("cutomer_name"))

        # Município do cliente do contrato: evita casar, por exemplo, o
        # "GABINETE DO PREFEITO" de Maranguape com o cliente de Baturité.
        node["municipios"].update(municipios_contrato)

        variante = node["variantes"].get(contrato_id)
        if variante is None:
            variante = {
                "id": contrato_id,
                "numero": valor_seguro_para_texto(row.get("contract_number")),
                "municipios": set(),
                "itens": {},
            }
            node["variantes"][contrato_id] = variante
        variante["municipios"].update(municipios_contrato)

        # 2. Adiciona o Item (se existir) atrelado ao Contrato
        if pd.notna(item_nome) and item_nome != "":
            i_norm = normalizar(item_nome)
            info_item = {
                "id": item_id,
                "apelido_original": item_nome,
                "quantidade_total": row.get('quantity'),
                "quantidade_disponivel": row.get('available_quantity')
            }
            node["itens"][i_norm] = info_item
            variante["itens"][i_norm] = info_item

    return dict_map

def construir_dicionarios_por_aba(df_banco):
    """Um dicionário de contratos por aba — evita que um contrato de outra
    empresa seja usado e que homônimos ("GABINETE DO PREFEITO" em ALUCOM e
    MOREIA) colidam na mesma chave."""
    return {aba: construir_dicionario_mestre(df_banco, aba) for aba in MAPPINGS}

def selecionar_variante_do_cliente(node, cliente_nome):
    """Escolhe o contrato real (variante) de um nó com nomes homônimos.

    Ex.: "PROCURADORIA GERAL DO MUNICÍPIO" existe em Tauá, Juazeiro, Crato e
    Barbalha. O nome do cliente do equipamento indica o município; a variante
    com esse município é a dona do vínculo. Devolve ``None`` quando não dá
    para decidir (sem município no cliente ou mais de um candidato).
    """
    if not node:
        return None
    variantes = list((node.get("variantes") or {}).values())
    if len(variantes) <= 1:
        return variantes[0] if variantes else None

    municipios_cliente = tokens_municipio(cliente_nome)
    if not municipios_cliente:
        return None

    candidatos = [
        v for v in variantes
        if v.get("municipios") and (v["municipios"] & municipios_cliente)
    ]
    if not candidatos:
        return None
    return max(
        candidatos,
        key=lambda v: (len(v["municipios"] & municipios_cliente), -len(v["municipios"])),
    )

def numero_do_contrato(aba, contrato_bruto, dict_mestre=None, contract_id=None):
    """Número de exibição (``contracts.number``) do contrato do grupo.

    Usado no título do expander, antes do nome do contrato. Com ``contract_id``
    (o vínculo resolvido da linha/grupo) devolve o número daquela variante.
    Sem ele, devolve o número apenas quando o nome é inequívoco; nomes
    homônimos de municípios diferentes ficam sem número para não exibir o
    contrato errado.
    """
    if dict_mestre is None:
        dict_mestre = st.session_state.get("dict_mestre", {}).get(aba, {})
    if not dict_mestre or pd.isna(contrato_bruto) or str(contrato_bruto).strip() == "":
        return ""

    c_norm = normalizar(contrato_bruto)
    if c_norm in dict_mestre:
        chave_contrato = c_norm
    else:
        # Só aceita casamento por palavra completa: evita exibir o número de
        # um contrato maior cujo nome apenas começa/termina com o do grupo.
        chave_contrato = next(
            (
                key
                for key in dict_mestre
                if key.startswith(c_norm + " ") or c_norm.startswith(key + " ")
            ),
            None,
        )
    if not chave_contrato:
        return ""

    node = dict_mestre[chave_contrato]
    variantes = list((node.get("variantes") or {}).values())

    if contract_id is not None and not pd.isna(contract_id):
        for variante in variantes:
            if str(variante.get("id")) == str(contract_id):
                return variante.get("numero") or ""

    numeros = {v.get("numero") for v in variantes if v.get("numero")}
    if len(numeros) > 1:
        return ""
    return node.get("numero") or ""

def obter_itens_do_contrato(aba, contrato_bruto, dict_mestre=None, contract_id=None):
    """Retorna os nomes dos itens (apelidos) disponíveis para o dropdown do Streamlit.

    Com ``contract_id`` (variante já resolvida do grupo), devolve só os itens
    daquele contrato real; sem ele, mantém a união dos homônimos.
    """
    if dict_mestre is None:
        dict_mestre = st.session_state.get("dict_mestre", {}).get(aba, {})
    if not dict_mestre or pd.isna(contrato_bruto) or str(contrato_bruto).strip() == "":
        return []

    c_norm = normalizar(contrato_bruto)
    chave_contrato = next((key for key in dict_mestre.keys() if key == c_norm or key.startswith(c_norm) or c_norm.startswith(key)), None)
    
    if not chave_contrato:
        return []

    node = dict_mestre[chave_contrato]
    if contract_id is not None and not pd.isna(contract_id):
        for variante in (node.get("variantes") or {}).values():
            if str(variante.get("id")) == str(contract_id):
                return sorted({
                    item_info["apelido_original"]
                    for item_info in (variante.get("itens") or {}).values()
                })

    return sorted({item_info["apelido_original"] for item_info in node["itens"].values()})


_CATALOGO_KITS_CACHE = None


def _catalogo_kits_normalizado():
    """Catálogo ``types.is_kit`` (nome normalizado -> ``(id, is_kit)``), cacheado."""
    global _CATALOGO_KITS_CACHE
    if _CATALOGO_KITS_CACHE is None:
        from services.rules_engine import carregar_catalogo_kits
        try:
            _CATALOGO_KITS_CACHE = carregar_catalogo_kits()
        except Exception:
            _CATALOGO_KITS_CACHE = {}
    return _CATALOGO_KITS_CACHE


def _item_e_kit(apelido, catalogo=None):
    """Heurística A6: o apelido do item corresponde a um tipo de kit?"""
    if catalogo is None:
        catalogo = _catalogo_kits_normalizado()
    nome = normalizar(apelido)
    if not nome:
        return False
    entrada = catalogo.get(nome)
    if entrada is not None:
        return bool(entrada[1])
    for chave, (_tid, flag) in catalogo.items():
        if flag and chave and (chave in nome or nome in chave):
            return True
    return False


def obter_itens_hospedeiros_do_contrato(aba, contrato_bruto, dict_mestre=None, contract_id=None):
    """Itens do contrato candidatos a HOSPEDEIRO de um kit (``types.is_kit = 0``).

    Remove os itens cujo apelido casa com um tipo de kit; o restante é o que o
    dropdown de um kit pode oferecer (Seção A6 do PLANO_KITS).
    """
    itens = obter_itens_do_contrato(
        aba, contrato_bruto, dict_mestre=dict_mestre, contract_id=contract_id
    )
    catalogo = _catalogo_kits_normalizado()
    return [item for item in itens if not _item_e_kit(item, catalogo)]

# Colunas de classificação preenchidas pelo usuário na tabela.
COLUNAS_FLAGS = ("IS_EXTRA_KIT", "IS_AVULSO")
# Colunas de kit exportadas para o parquet (contrato exato com o loader).
COLUNAS_KIT = ("KIT_PARENT_CONTRACT_ITEM_ID", "KIT_TYPE_ID", "KIT_STATUS")
# Flags zeradas quando o usuário muda a flag para "Não" (regra 2): sair de kit
# remove o vínculo, então IS_EXTRA_KIT entra aqui.
FLAGS_ZERADAS_COM_ITEM = ("IS_EXTRA_KIT", "IS_AVULSO")
# Flag zerada apenas por ESCOLHER um item de contrato (regra 1). IS_EXTRA_KIT
# NÃO entra: no modelo novo o item de um kit é o HOSPEDEIRO do kit e deve
# coexistir com a flag (Seção A2 do PLANO_KITS).
FLAGS_ZERADAS_AO_ESCOLHER_ITEM = ("IS_AVULSO",)

def _flag_para_bool(valor):
    """Converte o valor da célula (checkbox/Sim/Não/vazio) em True/False/None."""
    if valor is None:
        return None
    if isinstance(valor, (bool, np.bool_)):
        return bool(valor)
    try:
        if pd.isna(valor):
            return None
    except (TypeError, ValueError):
        return None
    if isinstance(valor, (int, float)):
        return bool(valor) if int(valor) in (0, 1) else None
    texto = str(valor).strip().upper()
    if texto in {"SIM", "S", "TRUE", "1", "YES"}:
        return True
    if texto in {"NAO", "NÃO", "N", "FALSE", "0", "NO"}:
        return False
    return None

def _serie_flag(serie):
    return serie.map(_flag_para_bool) if serie is not None else None

def _serie_preenchida(serie):
    if serie is None:
        return None
    return serie.notna() & (serie.astype(str).str.strip() != "")

def aplicar_regras_flags(df_novo, df_anterior=None):
    """Regras de IS_EXTRA_KIT / IS_AVULSO (modelo novo: kit tem hospedeiro).

    1. Ao escolher um item de contrato, apenas ``IS_AVULSO`` vai para "Não".
       ``IS_EXTRA_KIT`` **não** é zerado: o item de um kit é o item HOSPEDEIRO
       do kit e a flag coexiste com ele (Seção A2 do PLANO_KITS).
    2. Se o usuário mudar ``IS_EXTRA_KIT`` ou ``IS_AVULSO`` para "Não"
       (vindo de "Sim"/vazio), o item de contrato é apagado:
       ``ITEM_DO_CONTRATO`` e ``CONTRACT_ITEM_ID`` recebem ``None``.
    3. ``IS_AVULSO`` marcado ("Sim") desliga o equipamento do contrato:
       ``CONTRATO``, ``CONTRACT_ID``, ``ITEM_DO_CONTRATO`` e
       ``CONTRACT_ITEM_ID`` recebem ``None`` — sobra só o vínculo com o
       cliente. É invariante: vale em qualquer chamada das regras (carga,
       edição, batch), sem depender de ``df_anterior``.

    Exceção explícita: ``IS_EXTRA_KIT = Sim`` exige ``ITEM_DO_CONTRATO``
    preenchido **ou** ``KIT_STATUS='SEM_PAI'``. Um kit sem item e sem o selo de
    ``SEM_PAI`` é marcado como ``SEM_PAI`` (não é esvaziado silenciosamente).

    ``df_anterior`` é o estado da tabela antes da edição; sem ele (carga
    inicial/batch) só a regra 1 é aplicada a linhas ainda sem valor.
    """
    if df_novo is None or df_novo.empty:
        return df_novo

    df_novo = df_novo.copy()
    for col in COLUNAS_FLAGS:
        if col not in df_novo.columns:
            df_novo[col] = None

    anterior = None
    if df_anterior is not None and not df_anterior.empty:
        anterior = df_anterior.reindex(df_novo.index)

    # Regra 2: usuário mudou uma flag para "Não" -> apaga item e ID oficial.
    if anterior is not None:
        for col in FLAGS_ZERADAS_COM_ITEM:
            if col not in anterior.columns:
                continue
            antes = _serie_flag(anterior[col])
            agora = _serie_flag(df_novo[col])
            virou_nao = (agora == False) & (antes != False)
            if virou_nao.any():
                df_novo.loc[virou_nao, "ITEM_DO_CONTRATO"] = None
                df_novo.loc[virou_nao, "CONTRACT_ITEM_ID"] = None

    # Regra 1 (evento): item passou de vazio para preenchido.
    item_agora = _serie_preenchida(df_novo["ITEM_DO_CONTRATO"])
    item_antes = _serie_preenchida(anterior.get("ITEM_DO_CONTRATO")) if anterior is not None else None
    if item_antes is not None:
        setou_item = item_agora & ~item_antes
    else:
        # Sem estado anterior, só define o "Não" onde a flag ainda não existe.
        setou_item = item_agora
        for col in FLAGS_ZERADAS_AO_ESCOLHER_ITEM:
            setou_item = setou_item & df_novo[col].isna()

    if setou_item.any():
        for col in FLAGS_ZERADAS_AO_ESCOLHER_ITEM:
            df_novo.loc[setou_item, col] = False

    # Regra 3: avulso fica atrelado apenas ao cliente.
    avulso_agora = _serie_flag(df_novo["IS_AVULSO"])
    if avulso_agora is not None:
        eh_avulso = avulso_agora == True
        if eh_avulso.any():
            df_novo.loc[
                eh_avulso,
                ["CONTRATO", "CONTRACT_ID", "ITEM_DO_CONTRATO", "CONTRACT_ITEM_ID"],
            ] = None

    # A2: um kit pode ter o item HOSPEDEIRO preenchido. Se ficar sem item,
    # exige um status explícito de kit sem pai/contrato (SEM_PAI, SEM_CONTRATO,
    # TIPO_NAO_KIT, PAI_INVALIDO). Só marcamos SEM_PAI quando não houver status
    # algum — nunca sobrescrevemos um status já atribuído pelo pós-passe.
    if "KIT_STATUS" in df_novo.columns:
        kits = _serie_flag(df_novo["IS_EXTRA_KIT"]) == True
        sem_item = ~_serie_preenchida(df_novo["ITEM_DO_CONTRATO"])
        status = df_novo["KIT_STATUS"]
        status_ausente = (
            status.isna()
            | (status.astype(str).str.strip().isin(["", "None", "nan", "NaN", "SEM_STATUS"]))
        )
        invalidos = kits & sem_item & status_ausente
        if invalidos.any():
            df_novo.loc[invalidos, "KIT_STATUS"] = "SEM_PAI"
            df_novo.loc[invalidos, "ITEM_DO_CONTRATO"] = None
            df_novo.loc[invalidos, "CONTRACT_ITEM_ID"] = None

    return df_novo

def aplicar_automacao_no_dataframe(df_aba, aba, dict_mestre=None, df_anterior=None):
    """
    Valida as escolhas do usuário/IA e preenche as colunas oficiais de ID do banco de dados 
    (CONTRACT_ID e CONTRACT_ITEM_ID) em tempo real, usando apenas os contratos
    da aba informada.
    """
    if dict_mestre is None:
        dict_mestre = st.session_state.get("dict_mestre", {}).get(aba, {})
    if df_aba is None or df_aba.empty:
        return df_aba
    if not dict_mestre:
        return aplicar_regras_flags(df_aba, df_anterior)

    # Regras de IS_EXTRA_KIT/IS_AVULSO antes da validação: podem
    # limpar ITEM_DO_CONTRATO (e o CONTRACT_ITEM_ID é recalculado abaixo).
    df_aba = aplicar_regras_flags(df_aba, df_anterior)

    # O mesmo (contrato, item, cliente) se repete em muitos equipamentos da
    # aba. Memoiza o resultado por combinação: validar um único equipamento
    # custa uma normalização + busca; repetir para 44 mil linhas custa caro.
    cache_validacao = {}

    def _calcular_validacao(contrato_atual, item_atual, cliente_atual):
        if pd.isna(contrato_atual) or str(contrato_atual).strip() == "":
            return (None, None, True)

        c_norm = normalizar(contrato_atual)

        chave_contrato = None
        if c_norm in dict_mestre:
            chave_contrato = c_norm
        else:
            chave_contrato = next((key for key in dict_mestre.keys() if key.startswith(c_norm + " ") or c_norm.startswith(key + " ")), None)

        # Contrato digitado não existe no banco? Falha.
        if not chave_contrato:
            return (None, None, True)

        node = dict_mestre[chave_contrato]
        # Nome homônimo em vários municípios: o cliente da linha decide qual
        # contrato real (variante) recebe o vínculo. Sem decisão, usa o nó
        # como antes (comportamento legado).
        variante = selecionar_variante_do_cliente(node, cliente_atual)
        base = variante or node
        contract_id = base["id"]
        itens = base.get("itens") or {}

        # Tem contrato mas não tem item? Retorna só o ID do contrato.
        if pd.isna(item_atual) or str(item_atual).strip() == "" or str(item_atual) == '⬇ selecione um item':
            return (contract_id, None, False)

        i_norm = normalizar(item_atual)

        # Item válido? Retorna ID do Contrato e ID do Item.
        if i_norm in itens:
            item_id = itens[i_norm]["id"]
            return (contract_id, item_id, False)

        # Falhou na validação do item
        return (contract_id, None, True)

    # Itera por posição em vez de ``apply`` (que cria um ``pd.Series`` por
    # linha). Em abas de 40 mil equipamentos a diferença é de segundos.
    n = len(df_aba)
    if "CONTRATO" in df_aba.columns:
        contratos = df_aba["CONTRATO"].tolist()
    else:
        contratos = [None] * n
    if "ITEM_DO_CONTRATO" in df_aba.columns:
        itens = df_aba["ITEM_DO_CONTRATO"].tolist()
    else:
        itens = [None] * n
    if "CLIENTE_NOME" in df_aba.columns:
        clientes = df_aba["CLIENTE_NOME"].tolist()
    else:
        clientes = [None] * n

    contract_ids = []
    item_ids = []
    erros = []
    for contrato_atual, item_atual, cliente_atual in zip(contratos, itens, clientes):
        chave_cache = (contrato_atual, item_atual, cliente_atual)
        try:
            resultado = cache_validacao.get(chave_cache)
        except TypeError:
            # Valor não hashable: valida sem cache.
            resultado = _calcular_validacao(contrato_atual, item_atual, cliente_atual)
        else:
            if resultado is None:
                resultado = _calcular_validacao(contrato_atual, item_atual, cliente_atual)
                try:
                    cache_validacao[chave_cache] = resultado
                except TypeError:
                    pass

        contract_ids.append(resultado[0])
        item_ids.append(resultado[1])
        erros.append(resultado[2])

    df_aba["CONTRACT_ID"] = contract_ids
    df_aba["CONTRACT_ITEM_ID"] = item_ids

    erros_mask = pd.Series(erros, index=df_aba.index) == True
    if erros_mask.sum() > 0:
        df_aba.loc[erros_mask, "ITEM_DO_CONTRATO"] = None
        df_aba.loc[erros_mask, "CONTRACT_ITEM_ID"] = None

    return df_aba

def montar_colunas_base(df_bruto, aba, existente=None):
    df_montado = pd.DataFrame()
    df_montado['CLIENTE_ID'] = df_bruto['id_cliente'].apply(valor_seguro_para_texto)
    df_montado['CLIENTE_NOME'] = df_bruto['nome_cliente'].apply(valor_seguro_para_texto)
    df_montado['EQUIPAMENTO_ID'] = df_bruto['id_equipamento'].apply(valor_seguro_para_texto)
    df_montado['TOMBO'] = df_bruto['tombo'].apply(valor_seguro_para_texto)
    df_montado['EQUIPAMENTO_NOME'] = df_bruto['nome_equipamentos'].apply(valor_seguro_para_texto)
    df_montado['ORGAO_ID'] = df_bruto['orgao_id'].apply(valor_seguro_para_texto)
    # Tipo do equipamento: id (legado, ``aluguel_tipos.id``) e nome do tipo
    # (``aluguel_tipos.nome``). A classificação de kit (A3) usa o NOME do tipo,
    # porque o id do legado é de outro espaço que ``types.id`` no banco novo.
    df_montado['tipo_id'] = (
        df_bruto['tipo_id'].apply(valor_seguro_para_texto)
        if 'tipo_id' in df_bruto.columns
        else None
    )
    df_montado['tipo_nome'] = (
        df_bruto['tipo_nome'].apply(valor_seguro_para_texto)
        if 'tipo_nome' in df_bruto.columns
        else None
    )

    # Substituímos as colunas legadas pelo CONTRACT_ITEM_ID; as colunas de kit
    # entram já vazias para o parquet exportar sempre os mesmos nomes (A5).
    colunas_restantes = ["CONTRACT_ID", "CONTRATO", "CONTRACT_ITEM_ID", "ITEM_DO_CONTRATO",
                         *COLUNAS_FLAGS, *COLUNAS_KIT]
    for col in colunas_restantes:
        df_montado[col] = None

    if existente is None:
        existente = st.session_state.get(aba)
    if existente is not None and not existente.empty:
        df_existente = existente
        if 'EQUIPAMENTO_ID' in df_existente.columns:
            map_contrato = df_existente.dropna(subset=['CONTRATO']).set_index('EQUIPAMENTO_ID')['CONTRATO'].to_dict()
            map_item = df_existente.dropna(subset=['ITEM_DO_CONTRATO']).set_index('EQUIPAMENTO_ID')['ITEM_DO_CONTRATO'].to_dict()
            df_montado['CONTRATO'] = df_montado['EQUIPAMENTO_ID'].map(map_contrato).replace({np.nan: None})
            df_montado['ITEM_DO_CONTRATO'] = df_montado['EQUIPAMENTO_ID'].map(map_item).replace({np.nan: None})
            for col in (*COLUNAS_FLAGS, *COLUNAS_KIT):
                if col not in df_existente.columns:
                    continue
                mapa_flag = (
                    df_existente.dropna(subset=[col])
                    .set_index('EQUIPAMENTO_ID')[col]
                    .to_dict()
                )
                if mapa_flag:
                    df_montado[col] = df_montado['EQUIPAMENTO_ID'].map(mapa_flag).replace({np.nan: None})

    return df_montado

def construir_tabela_organizacao(df_bruto, aba, dict_mestre=None, existente=None,
                                 ids_travados=None):
    df_montado = montar_colunas_base(df_bruto, aba, existente=existente)
    df_montado = aplicar_automacao_no_dataframe(df_montado, aba, dict_mestre=dict_mestre)
    df_montado = remover_itens_travados(df_montado, aba, ids_travados=ids_travados)
    return df_montado

def sincronizar_todas_as_abas(engine_relatorio, dicts_por_aba=None):
    """
    Busca os dados de equipamentos na fonte do Relatório Base e monta as abas.
    """
    if dicts_por_aba is None:
        dicts_por_aba = st.session_state.get("dict_mestre") or {}
    lista_dfs_brutos = []
    for aba, lista_ids in MAPPINGS.items():
        df_bruto = buscar_dados_por_orgao(engine_relatorio, lista_ids)
        df_bruto['aba_origem'] = aba
        lista_dfs_brutos.append(df_bruto)
        st.session_state[aba] = construir_tabela_organizacao(
            df_bruto, aba, dict_mestre=dicts_por_aba.get(aba)
        )

    if lista_dfs_brutos:
        df_relatorio = pd.concat(lista_dfs_brutos, ignore_index=True)
        st.session_state["df_relatorio"] = df_relatorio
        RELATORIO_BANCO_PATH.parent.mkdir(parents=True, exist_ok=True)
        df_relatorio.to_csv(RELATORIO_BANCO_PATH, index=False)