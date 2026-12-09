import pandas as pd
import re
import logging
from rapidfuzz import fuzz
from utils.text_processing import normalizar, tokens_municipio
from core.config import IS_KIT, DE_PARA_CLIENTES, CLIENTES_IGNORADOS, SUBSTITUICOES_TERMOS, CONTRATOS_POLI_MONO
from core.database import obter_conexao_novo
from sqlalchemy import text

logger = logging.getLogger(__name__)

def carregar_catalogo_kits(engine=None):
    """Return normalized type name -> (type id, is-kit), falling back offline."""
    try:
        engine = engine or obter_conexao_novo()
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT id, name, is_kit FROM types")).fetchall()
        catalog = {normalizar(name): (type_id, bool(is_kit)) for type_id, name, is_kit in rows}
        logger.info("Kit classification source: types (%d types)", len(catalog))
        return catalog
    except Exception as exc:
        logger.warning("Kit classification source: static list (types lookup failed: %s)", exc)
        return {normalizar(name): (None, True) for name in IS_KIT}

# Palavras que não distinguem contratos no teste de cobertura. Fica no nível do
# módulo para ser reutilizada pelo índice pré-computado dos contratos.
_STOP_WORDS_CONTRATO = {
    "DE", "DA", "DO", "DAS", "DOS", "SECRETARIA", "DEPARTAMENTO", "ESTADUAL",
    "MUNICIPAL", "PREFEITURA", "PREF", "MUNICIPIO", "CONTRATO", "SEC", "ADM",
    "P", "M",
}

# Detecção de kit por regex (uma busca por equipamento em vez de varrer a lista
# IS_KIT inteira). Mesmo comportamento de ``any(cat.upper() in equip_nome)``.
_KIT_REGEX = (
    re.compile("|".join(re.escape(str(cat).upper()) for cat in IS_KIT))
    if IS_KIT
    else None
)

class MotorDeRegras:
    def __init__(self, opcoes_contratos, dict_mestre):
        self.opcoes_contratos = opcoes_contratos
        self.dict_mestre = dict_mestre
        # True quando o contrato da linha veio de um DE/PARA explícito.
        # Nesse caso o vínculo é determinístico e não deve ser descartado
        # pelo escudo de kits.
        self._vinculo_explicito = False

        # True quando o contrato casou por nome de forma forte (substring
        # exata ou cobertura total das palavras-chave). Kits sem item previsto
        # mantêm o contrato nesse caso; só os matches fracos são ejetados.
        self._match_forte = False

        # Índice de municípios presentes nos contratos (criado sob demanda)
        self._municipios_conhecidos = None

        # Caches por execução de auto-preenchimento. O mesmo cliente/contrato
        # se repete em centenas de equipamentos; sem cache o motor re-normaliza
        # o nome de todos os contratos para cada linha (o que dominava o tempo).
        self._cache_municipios_cliente = {}
        self._cache_cliente_norm = {}
        self._cache_itens_contrato = {}
        self._cache_itens_normalizados = {}
        self._cache_contrato_cliente = {}

        # DE/PARA e opções de contrato são fixos durante a execução: normaliza
        # uma única vez em vez de a cada linha.
        self._depara = [
            (normalizar(chave), normalizar(alvo))
            for chave, alvo in DE_PARA_CLIENTES.items()
            if normalizar(chave)
        ]
        self._opcoes_preparadas = self._preparar_opcoes()
        self.dict_is_kit = carregar_catalogo_kits()
        # Nomes de tipo marcados como kit, do mais longo ao mais curto: permite
        # casar o nome do equipamento ao tipo de kit mais específico (Seção A3).
        self._nomes_kit = sorted(
            (n for n, (tid, flag) in self.dict_is_kit.items() if flag and n),
            key=len,
            reverse=True,
        )

        # 🧠 O CÉREBRO
        self.regras_contrato = [
            self._regra_de_para_explicito,
            self._regra_contrato_mte,
            self._regra_contrato_mt,
            self._regra_contrato_por_similaridade,
        ]
        self.regras_item = [
            self._regra_item_detran_ma,
            self._regra_itens_poli_mono,
            self._regra_itens_micro_notebook,
            self._regra_item_por_similaridade,
            self._regra_item_unico_fallback,
        ]
        self.regras = self.regras_contrato + self.regras_item

    def _preparar_opcoes(self):
        """Pré-computa tudo que não muda entre linhas para cada contrato."""
        preparadas = []
        for opcao in self.opcoes_contratos:
            if self._vazio(opcao):
                continue
            norm = normalizar(opcao)
            texto = " ".join(re.sub(r"[^A-Z0-9 ]", " ", norm).split())
            palavras = {
                p for p in set(texto.split()) - _STOP_WORDS_CONTRATO
                if not p.isdigit() and len(p) > 1
            }
            info = self.dict_mestre.get(norm) or {}
            upper = str(opcao).upper().strip()
            preparadas.append({
                "opcao": opcao,
                "norm": norm,
                "texto": texto,
                "palavras": palavras,
                "municipios": info.get("municipios") or set(),
                "is_mt": upper == "MT" or upper.startswith("MT -") or upper.startswith("MT "),
                "is_mte": "MTE" in upper,
            })
        return preparadas

    def _cliente_normalizado(self, cliente):
        chave = str(cliente)
        if chave not in self._cache_cliente_norm:
            self._cache_cliente_norm[chave] = normalizar(cliente)
        return self._cache_cliente_norm[chave]

    def _vazio(self, valor):
        """Ajudante Blindado: Detecta se o campo está vazio, seja NaN, None ou a string 'None'."""
        if pd.isna(valor):
            return True
        val_str = str(valor).strip().upper()
        return val_str in ["", "NONE", "NAN", "<NA>"]

    def processar_linha(self, row):
        contrato, item = self._processar(
            row.get('CONTRATO'),
            row.get('ITEM_DO_CONTRATO'),
            row.get('CLIENTE_NOME', ''),
            row.get('EQUIPAMENTO_NOME', ''),
        )
        return pd.Series([contrato, item])

    def processar_dataframe(self, df, indices=None):
        """Aplica o motor em várias linhas sem criar um ``pd.Series`` por linha.

        Retorna um DataFrame com ``CONTRATO`` e ``ITEM_DO_CONTRATO`` (mesmo
        índice de ``indices``). Evita o custo do ``DataFrame.apply`` por linha
        em abas com dezenas de milhares de equipamentos.
        """
        if indices is None:
            indices = df.index
        sub = df.loc[indices]
        if sub.empty:
            return pd.DataFrame(columns=["CONTRATO", "ITEM_DO_CONTRATO"], index=indices)

        n = len(sub)
        contratos = sub["CONTRATO"].tolist() if "CONTRATO" in sub.columns else [None] * n
        itens = sub["ITEM_DO_CONTRATO"].tolist() if "ITEM_DO_CONTRATO" in sub.columns else [None] * n
        clientes = sub["CLIENTE_NOME"].tolist() if "CLIENTE_NOME" in sub.columns else [""] * n
        equipamentos = (
            sub["EQUIPAMENTO_NOME"].tolist() if "EQUIPAMENTO_NOME" in sub.columns else [""] * n
        )
        tipos = sub["tipo_nome"].tolist() if "tipo_nome" in sub.columns else [None] * n

        pares = [
            self._processar(contrato, item, cliente, equipamento, tipo)
            for contrato, item, cliente, equipamento, tipo in zip(
                contratos, itens, clientes, equipamentos, tipos
            )
        ]
        result = pd.DataFrame(
            pares, columns=["CONTRATO", "ITEM_DO_CONTRATO"], index=sub.index
        )
        # Pós-passe de kits sobre o DataFrame INTEIRO (enxerga hospedeiros já
        # resolvidos fora do subconjunto), mas devolve só as linhas de indices.
        combined = df.copy()
        combined.loc[sub.index, ["CONTRATO", "ITEM_DO_CONTRATO"]] = result
        combined = self.aplicar_kits_por_cliente(combined)
        result["CONTRATO"] = combined.loc[sub.index, "CONTRATO"]
        result["ITEM_DO_CONTRATO"] = combined.loc[sub.index, "ITEM_DO_CONTRATO"]
        for col in ("IS_EXTRA_KIT", "KIT_PARENT_CONTRACT_ITEM_ID",
                    "KIT_TYPE_ID", "KIT_STATUS"):
            if col in combined.columns:
                result[col] = combined.loc[sub.index, col]
        return result

    def classificar_kit(self, equipamento_nome, tipo_nome=None):
        """Classifica a linha como kit: ``(is_kit, types_id)``.

        O ``dict_is_kit`` vem de ``SELECT id, name, is_kit FROM types``. A
        classificação usa o NOME DO TIPO do equipamento (``aluguel_tipos.nome``)
        e, só quando ele falta, cai para o nome do equipamento. Isso evita
        falsos positivos em que o nome do equipamento cita um kit como acessório
        ("MICRO ... GRAVADORA DE DVD"). O ``types_id`` devolvido é sempre válido
        em ``types`` (ou None no fallback offline).
        """
        chave_tipo = normalizar(tipo_nome) if tipo_nome is not None else ""
        if chave_tipo:
            entrada = self.dict_is_kit.get(chave_tipo)
            if entrada is not None:
                return bool(entrada[1]), entrada[0]
            for chave in self._nomes_kit:
                if chave in chave_tipo:
                    return True, self.dict_is_kit[chave][0]
            # Tipo conhecido que não casa nenhum kit: NÃO é kit.
            return False, None
        nome = normalizar(equipamento_nome)
        if not nome:
            return False, None
        entrada = self.dict_is_kit.get(nome)
        if entrada is not None:
            return bool(entrada[1]), entrada[0]
        for chave in self._nomes_kit:
            if chave in nome:
                return True, self.dict_is_kit[chave][0]
        return False, None

    def _preenchido(self, valor):
        if valor is None:
            return False
        try:
            if pd.isna(valor):
                return False
        except (TypeError, ValueError):
            pass
        return str(valor).strip().upper() not in ("", "NONE", "NAN", "<NA>")

    def _desempatar_por_familia(self, equipamento_nome, hosts):
        """Filtra os hospedeiros pela família esperada para o tipo de kit.

        MONITOR/TECLADO -> MICRO/NOTEBOOK; ESTABILIZADOR -> MICRO/NOTEBOOK/
        IMPRESSORA; NOBREAK -> IMPRESSORA. Sem correspondência, devolve a lista
        original (o chamador decide: mais de um -> SEM_PAI).
        """
        kind = normalizar(equipamento_nome)
        if any(x in kind for x in ("MONITOR", "TECLADO")):
            familias = ("MICRO", "NOTEBOOK")
        elif "ESTAB" in kind:
            familias = ("MICRO", "NOTEBOOK", "IMPRESSORA")
        elif "NOBREAK" in kind or "NO BREAK" in kind:
            familias = ("IMPRESSORA",)
        else:
            familias = ()
        if not familias:
            return hosts
        return [
            h for h in hosts
            if any(f in normalizar(h.get("ITEM_DO_CONTRATO", "")) for f in familias)
        ]

    def aplicar_kits_por_cliente(self, df):
        """Pós-passe (Seção A4): atribui a cada kit o item HOSPEDEIRO do cliente.

        - herda o item quando o grupo (cliente, contrato) tem exatamente 1
          item hospedeiro resolvido;
        - com 2+ hospedeiros, desempata por família; sem 1 único item ->
          ``SEM_PAI`` (nunca usa "primeiro item do contrato");
        - kit sem contrato -> ``SEM_CONTRATO``;
        - o hospedeiro nunca é outro kit (não aninha) e pertence ao mesmo grupo.
        """
        if df is None or df.empty:
            return df
        df = df.copy()
        for col in ("IS_EXTRA_KIT", "KIT_PARENT_CONTRACT_ITEM_ID",
                    "KIT_TYPE_ID", "KIT_STATUS"):
            if col not in df.columns:
                df[col] = None
            df[col] = df[col].astype(object)
        if "tipo_nome" not in df.columns:
            df["tipo_nome"] = None
        if "EQUIPAMENTO_NOME" not in df.columns:
            df["EQUIPAMENTO_NOME"] = ""

        kit_mask = pd.Series(False, index=df.index)
        tipo_ids = {}
        for idx in df.index:
            is_kit, tid = self.classificar_kit(
                df.at[idx, "EQUIPAMENTO_NOME"], df.at[idx, "tipo_nome"]
            )
            kit_mask.at[idx] = bool(is_kit)
            tipo_ids[idx] = tid
        df.loc[kit_mask, "IS_EXTRA_KIT"] = True

        # Hospedeiros: linhas que NÃO são kit e têm item resolvido.
        preenchido = df["ITEM_DO_CONTRATO"].map(self._preenchido)
        host_mask = (~kit_mask) & preenchido

        for col in ("CLIENTE_NOME", "CONTRATO"):
            if col not in df.columns:
                df[col] = None

        for _, grupo in df.groupby(["CLIENTE_NOME", "CONTRATO"], dropna=False):
            hosts = grupo[host_mask.loc[grupo.index]]
            vistos = {}
            for _, h in hosts.iterrows():
                item_id = h.get("CONTRACT_ITEM_ID")
                chave = (
                    "ID:" + str(item_id)
                    if self._preenchido(item_id)
                    else "ALIAS:" + normalizar(h.get("ITEM_DO_CONTRATO", ""))
                )
                vistos.setdefault(chave, h)
            hosts_unicos = list(vistos.values())

            for idx in grupo.index[kit_mask.loc[grupo.index]]:
                df.at[idx, "KIT_TYPE_ID"] = tipo_ids.get(idx)
                if not self._preenchido(df.at[idx, "CONTRATO"]):
                    df.at[idx, "KIT_STATUS"] = "SEM_CONTRATO"
                    df.at[idx, "ITEM_DO_CONTRATO"] = None
                    df.at[idx, "KIT_PARENT_CONTRACT_ITEM_ID"] = None
                    continue
                candidatos = hosts_unicos
                if len(hosts_unicos) > 1:
                    candidatos = self._desempatar_por_familia(
                        df.at[idx, "EQUIPAMENTO_NOME"], hosts_unicos
                    )
                if len(candidatos) == 1:
                    pai = candidatos[0]
                    apelido_pai = pai.get("ITEM_DO_CONTRATO")
                    parent_id = pai.get("CONTRACT_ITEM_ID")
                    if not self._preenchido(parent_id):
                        parent_id = self._id_item_do_contrato(
                            df.at[idx, "CONTRATO"], apelido_pai
                        )
                    df.at[idx, "ITEM_DO_CONTRATO"] = apelido_pai
                    df.at[idx, "KIT_PARENT_CONTRACT_ITEM_ID"] = (
                        parent_id if self._preenchido(parent_id) else None
                    )
                    df.at[idx, "KIT_STATUS"] = "ATRIBUIDO"
                else:
                    df.at[idx, "ITEM_DO_CONTRATO"] = None
                    df.at[idx, "KIT_PARENT_CONTRACT_ITEM_ID"] = None
                    df.at[idx, "KIT_STATUS"] = "SEM_PAI"
        return df

    def _processar(self, contrato_atual, item_atual, cliente_bruto, equip_bruto, tipo_bruto=None):
        # Contrato que já veio na linha (manual/rodada anterior). O auto-preenchimento
        # não pode apagar esse vínculo, mesmo em kit sem item.
        contrato_original = contrato_atual
        cliente = str(cliente_bruto).upper()
        equip_nome = str(equip_bruto).upper()

        # 1. 🚫 ESCUDO DA BLACKLIST
        cliente_tratado = cliente.strip()
        for ignorado in CLIENTES_IGNORADOS:
            if ignorado in cliente_tratado or cliente_tratado in ignorado:
                return None, None

        self._vinculo_explicito = False
        self._match_forte = False

        # 2. CONTRATO (as regras dependem só do cliente: cache por cliente)
        if self._vazio(contrato_atual):
            cache = self._cache_contrato_cliente.get(cliente)
            if cache is None:
                contrato_novo = contrato_atual
                for regra in self.regras_contrato:
                    contrato_novo, _ = regra(cliente, equip_nome, contrato_novo, item_atual)
                cache = (contrato_novo, self._vinculo_explicito, self._match_forte)
                self._cache_contrato_cliente[cliente] = cache
            contrato_atual, self._vinculo_explicito, self._match_forte = cache

        # 3. ITEM
        for regra in self.regras_item:
            # Se já tem os dois, para de tentar regras novas!
            if not self._vazio(contrato_atual) and not self._vazio(item_atual):
                break
            contrato_atual, item_atual = regra(cliente, equip_nome, contrato_atual, item_atual)

        # 4. 🛡️ ESCUDO DE KITS (Pós-Processamento)
        # Classifica pelo NOME DO TIPO (catálogo types.is_kit), com fallback para
        # a lista estática IS_KIT quando o catálogo não estiver disponível.
        is_kit, _tipo_kit = self.classificar_kit(equip_nome, tipo_bruto)
        if not is_kit:
            is_kit = bool(_KIT_REGEX and _KIT_REGEX.search(equip_nome))

        if is_kit:
            # Se a IA achou um item oficial faturável no contrato, concedemos o salvo-conduto.
            if not self._vazio(item_atual):
                pass 
            elif self._vinculo_explicito:
                # Cliente mapeado por DE/PARA explícito: mantém o contrato mesmo
                # sendo kit sem item previsto. O item fica vazio para escolha manual.
                pass
            elif self._match_forte:
                # Contrato casou por nome de forma inequívoca (substring exata
                # ou cobertura total): o kit continua no grupo do contrato,
                # apenas com o item vazio. Evita, por exemplo, que um
                # estabilizador da Procuradoria de Barbalha fique sem contrato.
                pass
            elif not self._vazio(contrato_original):
                # A linha já tinha contrato (escolha manual ou rodada anterior):
                # o auto-preenchimento preserva o vínculo e só deixa o item vazio.
                pass
            else:
                # Match fraco e sem item oficial? Ejeta!
                return None, None

        return contrato_atual, item_atual

    # =======================================================================
    # 📚 BIBLIOTECA DE REGRAS
    # =======================================================================

    def _regra_de_para_explicito(self, cliente, equip_nome, contrato, item):
        if self._vazio(contrato):
            # Comparação sem acentos/caixa: evita que "ALCANTARA" (sem acento)
            # deixe de casar com "ALCÂNTARA" em qualquer uma das pontas.
            cliente_norm = self._cliente_normalizado(cliente)
            if not cliente_norm:
                return contrato, item

            for chave_norm, alvo_norm in self._depara:
                if chave_norm in cliente_norm or cliente_norm in chave_norm:
                    for preparada in self._opcoes_preparadas:
                        if preparada["norm"] == alvo_norm:
                            # Vínculo determinístico: protegido do escudo de kits.
                            self._vinculo_explicito = True
                            return preparada["opcao"], item
        return contrato, item
    
    def _regra_contrato_mte(self, cliente, equip_nome, contrato, item):
        if self._vazio(contrato):
            if "MTE" in cliente:
                for preparada in self._opcoes_preparadas:
                    if preparada["is_mte"]:
                        self._match_forte = True
                        return preparada["opcao"], item
        return contrato, item
    
    def _regra_contrato_mt(self, cliente, equip_nome, contrato, item):
        if self._vazio(contrato):
            if "MINISTERIO DOS TRANSPORTE" in cliente or "MINISTÉRIO DOS TRANSPORTE" in cliente:
                for preparada in self._opcoes_preparadas:
                    if preparada["is_mt"]:
                        self._match_forte = True
                        return preparada["opcao"], item
        return contrato, item
    
    def _texto_chave(self, valor):
        """Texto normalizado (sem acento/pontuação) para comparação de contratos."""
        return " ".join(re.sub(r"[^A-Z0-9 ]", " ", normalizar(valor)).split())

    def _indice_municipios(self):
        """Tokens de município que aparecem nos contratos do dicionário mestre."""
        if self._municipios_conhecidos is None:
            conhecidos = set()
            for info in self.dict_mestre.values():
                conhecidos.update(info.get("municipios") or ())
            self._municipios_conhecidos = conhecidos
        return self._municipios_conhecidos

    def _municipios_do_cliente(self, cliente):
        """Município citado no próprio nome do cliente do equipamento.

        Ex.: 'P M DE BATURITE - GABINETE DO PREFEITO' -> {'BATURITE'}
        """
        chave = str(cliente)
        cache = self._cache_municipios_cliente.get(chave)
        if cache is None:
            tokens = tokens_municipio(cliente)
            if not tokens:
                # Sem marcador municipal no início, ainda detecta a menção a um
                # município que existe no banco (ex.: 'SECRETARIA DE SAUDE CAUCAIA').
                # Nomes de empresa/consórcio/UFSC tendem a não colidir com
                # municípios; e a guarda só descarta contratos cujo município divergir.
                palavras = set(re.sub(r"[^A-Z0-9 ]", " ", normalizar(cliente)).split())
                tokens = palavras & self._indice_municipios()
            cache = tokens
            self._cache_municipios_cliente[chave] = cache
        return cache

    def _regra_contrato_por_similaridade(self, cliente, equip_nome, contrato, item):
        if not self._vazio(contrato):
            return contrato, item

        cliente_limpo = str(cliente).upper().strip()

        # Limpa o cliente com os De-Para de termos
        for termo_original, substituto in SUBSTITUICOES_TERMOS.items():
            if termo_original in cliente_limpo:
                cliente_limpo = cliente_limpo.replace(termo_original, substituto)

        # Comparação sem acento/pontuação: "ASSISTENCIA" casa com
        # "ASSISTÊNCIA" e "INFRAESTRUTURA," casa com "INFRAESTRUTURA".
        cliente_limpo = self._texto_chave(cliente_limpo)
        if not cliente_limpo:
            return contrato, item

        # =====================================================================
        # 🛡️ FILTRO MT (BLINDAGEM ABSOLUTA) + 🏛️ GUARDA DE MUNICÍPIO
        # Nomes genéricos (GABINETE DO PREFEITO, PROCURADORIA GERAL...) existem
        # em vários municípios. Se o cliente cita um município conhecido, só
        # aceita contratos do mesmo município (ou sem município identificável).
        # Os municípios/palavras de cada contrato já vêm pré-computados.
        # =====================================================================
        municipios_cliente = self._municipios_do_cliente(cliente)
        is_minist = "MINIST" in cliente_limpo and "TRANSPORT" in cliente_limpo

        opcoes_permitidas = []
        for preparada in self._opcoes_preparadas:
            if preparada["is_mt"] and not is_minist:
                # O contrato MT não pode ser avaliado pela IA a menos que o
                # cliente seja explicitamente o Ministério dos Transportes.
                continue
            municipios_contrato = preparada["municipios"]
            if (
                municipios_cliente
                and municipios_contrato
                and not (municipios_contrato & municipios_cliente)
            ):
                continue
            opcoes_permitidas.append(preparada)

        # 1. TESTE RÁPIDO: Substring Exata Bidirecional
        for preparada in opcoes_permitidas:
            texto = preparada["texto"]
            if texto and texto in cliente_limpo:
                self._match_forte = True
                return preparada["opcao"], item
            if len(cliente_limpo) >= 4 and cliente_limpo in texto:
                self._match_forte = True
                return preparada["opcao"], item

        # 2. TESTE DE COBERTURA: Fatias de palavras com Cobertura Reversa
        palavras_chave_cliente = {
            p for p in set(cliente_limpo.split()) - _STOP_WORDS_CONTRATO
            if not p.isdigit() and len(p) > 1
        }

        melhor_match = None
        maior_score = 0.0

        for preparada in opcoes_permitidas:
            palavras_chave_contrato = preparada["palavras"]
            if not palavras_chave_contrato:
                continue

            intersecao = palavras_chave_cliente & palavras_chave_contrato
            if not intersecao:
                continue

            score_cobertura = len(intersecao) / len(palavras_chave_contrato)
            if palavras_chave_cliente:
                score_reverso = len(intersecao) / len(palavras_chave_cliente)
                if score_reverso >= 0.99 and len(intersecao) >= 2:
                    score_cobertura = 1.0

            if score_cobertura == 1.0:
                self._match_forte = True
                return preparada["opcao"], item

            if score_cobertura > 0.7 and score_cobertura > maior_score:
                maior_score = score_cobertura
                melhor_match = preparada["opcao"]

        if melhor_match:
            return melhor_match, item
        return contrato, item
    
    def _regra_item_detran_ma(self, cliente, equip_nome, contrato, item):
        if not self._vazio(contrato) and "DETRAN MA" in str(contrato).upper():
            if self._vazio(item):
                itens_possiveis = self._obter_itens_do_contrato(contrato)
                if "NOTEBOOK" in equip_nome:
                    item_sugerido = next((i for i in itens_possiveis if "NOTEBOOK" in str(i).upper()), None)
                else:
                    item_sugerido = next((i for i in itens_possiveis if "MICRO" in str(i).upper()), None)
                if item_sugerido: return contrato, item_sugerido
        return contrato, item
    
    def _regra_itens_poli_mono(self, cliente, equip_nome, contrato, item):
        if self._vazio(contrato) or not self._vazio(item):
            return contrato, item

        palavras_impressao = ["MULTIFUNCIONAL", "IMPRESSORA", "MONO", "COLOR", "POLI", "JATO DE TINTA", "LASER"]
        if not any(p in equip_nome for p in palavras_impressao):
            return contrato, item

        itens = self._itens_normalizados(contrato)
        is_a3 = "A3" in equip_nome

        def primeiro(predicado):
            for original, norm, _limpo in itens:
                if predicado(norm):
                    return original
            return None

        item_sugerido = None
        if "MONO" in equip_nome:
            if is_a3:
                item_sugerido = primeiro(lambda t: "MONO" in t and "A3" in t)
                if not item_sugerido:
                    item_sugerido = primeiro(lambda t: "MONO" in t)
            else:
                item_sugerido = primeiro(lambda t: "MONO" in t and "A4" in t)
                if not item_sugerido:
                    item_sugerido = primeiro(lambda t: "MONO" in t and "A3" not in t)
        elif "COLOR" in equip_nome or "POLI" in equip_nome or "JATO DE TINTA" in equip_nome:
            def eh_color(t):
                return "POLI" in t or "COLOR" in t or "JATO DE TINTA" in t

            if is_a3:
                item_sugerido = primeiro(lambda t: eh_color(t) and "A3" in t)
                if not item_sugerido:
                    item_sugerido = primeiro(eh_color)
            else:
                item_sugerido = primeiro(lambda t: eh_color(t) and "A4" in t)
                if not item_sugerido:
                    item_sugerido = primeiro(lambda t: eh_color(t) and "A3" not in t)

        if item_sugerido:
            return contrato, item_sugerido
        return contrato, item

    def _regra_itens_micro_notebook(self, cliente, equip_nome, contrato, item):
        """Regra Escalável: Triagem inteligente para famílias de Computadores e Notebooks."""
        if self._vazio(contrato) or not self._vazio(item):
            return contrato, item

        # Palavras-chave que definem as famílias
        palavras_micro = ["THINKCENTRE", "MICRO", "COMPUTADOR", "DESKTOP", "PC", "CPU"]
        palavras_note = ["NOTEBOOK", "LAPTOP"]

        is_micro = any(p in equip_nome for p in palavras_micro)
        is_note = any(p in equip_nome for p in palavras_note)
        if not (is_micro or is_note):
            return contrato, item

        if is_note:
            palavras = palavras_note
        else:
            palavras = palavras_micro

        for original, norm, _limpo in self._itens_normalizados(contrato):
            if any(p in norm for p in palavras):
                return contrato, original
        return contrato, item

    def _regra_item_por_similaridade(self, cliente, equip_nome, contrato, item):
        if self._vazio(contrato) or not self._vazio(item):
            return contrato, item

        itens = self._itens_normalizados(contrato)
        if not itens:
            return contrato, item

        melhor_score = 0
        melhor_match = None

        # Limpeza cirúrgica mantendo letras e números (I5, 700, A03, 32GB, 128GB)
        equip_limpo = re.sub(r'[^A-Z0-9\s]', ' ', equip_nome.upper())
        equip_expandido = f" {equip_limpo} "
        sinonimos = {
            " MICRO ": " MICROCOMPUTADOR PC DESKTOP ",
            " PC ": " MICROCOMPUTADOR DESKTOP ",
            " NOTE ": " NOTEBOOK LAPTOP ",
            " TV ": " SMART TV TELEVISAO ",
            " IMP ": " IMPRESSORA ",
            " CELULAR ": " CELULAR SMARTPHONE ",
            " SMARTPHONE ": " CELULAR SMARTPHONE "
        }

        for abrev, expansao in sinonimos.items():
            if abrev in equip_expandido:
                # Adiciona a expansão na string base para a matemática do RapidFuzz cruzar os dados
                equip_expandido = equip_expandido.replace(abrev, f" {expansao} ")

        equip_expandido = equip_expandido.strip()

        for item_oficial, _norm, item_limpo in itens:
            # O token_set_ratio isola as palavras em comum. '
            # Ele vai capturar o "A03" e "32GB" perfeitamente e jogar a nota lá pra cima!
            score = fuzz.token_set_ratio(equip_expandido, item_limpo)

            if score > melhor_score:
                melhor_score = score
                melhor_match = item_oficial

        # Ajustado para 65: captura perfeitamente as palavras exatas em comum
        if melhor_score >= 65:
            return contrato, melhor_match
        return contrato, item
    
    def _regra_item_unico_fallback(self, cliente, equip_nome, contrato, item):
        """Regra Fallback: Se o contrato possui apenas 1 item no banco, atrela automaticamente."""
        # Só executa se o contrato está preenchido e o item sobreviveu vazio até aqui
        if not self._vazio(contrato) and self._vazio(item):
            itens_oficiais = self._obter_itens_do_contrato(contrato)
            
            # Se a lista de itens desse contrato tiver exatamente o tamanho 1
            if len(itens_oficiais) == 1:
                # Preenche com o único item existente!
                return contrato, itens_oficiais[0]
                
        return contrato, item
    # =======================================================================
    # 🔧 MÉTODOS AUXILIARES
    # =======================================================================
    def _id_item_do_contrato(self, contrato_texto, item_apelido):
        """``contract_items.id`` do item (pelo apelido) dentro do contrato.

        Usado para preencher ``KIT_PARENT_CONTRACT_ITEM_ID`` no pós-passe, já
        que o item do hospedeiro pode ter sido resolvido pelo motor nesta
        mesma rodada (e ainda não ter passado pela validação de IDs).
        """
        if self._vazio(contrato_texto) or self._vazio(item_apelido):
            return None
        c_norm = normalizar(contrato_texto)
        if c_norm in self.dict_mestre:
            chave = c_norm
        else:
            chave = next(
                (k for k in self.dict_mestre
                 if k.startswith(c_norm + " ") or c_norm.startswith(k + " ")),
                None,
            )
        if not chave:
            return None
        itens = self.dict_mestre[chave].get("itens") or {}
        entrada = itens.get(normalizar(item_apelido))
        if entrada:
            return entrada.get("id")
        return None

    def _obter_itens_do_contrato(self, contrato_texto):
        if not self.dict_mestre or self._vazio(contrato_texto):
            return []

        # Cache por contrato: o mesmo contrato se repete em muitos equipamentos.
        cache_key = str(contrato_texto)
        cache = self._cache_itens_contrato.get(cache_key)
        if cache is not None:
            return cache

        c_norm = normalizar(contrato_texto)
        chave = None

        if c_norm in self.dict_mestre:
            chave = c_norm
        else:
            chave = next((k for k in self.dict_mestre.keys() if k.startswith(c_norm + " ") or c_norm.startswith(k + " ")), None)

        if not chave:
            itens = []
        else:
            itens = [dados["apelido_original"] for dados in self.dict_mestre[chave]["itens"].values()]

        self._cache_itens_contrato[cache_key] = itens
        return itens

    def _itens_normalizados(self, contrato_texto):
        """Itens do contrato com as normalizações já feitas.

        Devolve ``[(original, texto_normalizado, texto_limpo), ...]``; evita
        re-normalizar o mesmo item para cada equipamento da mesma linha de
        contrato.
        """
        cache_key = str(contrato_texto)
        cache = self._cache_itens_normalizados.get(cache_key)
        if cache is None:
            cache = [
                (
                    item,
                    normalizar(item),
                    re.sub(r"[^A-Z0-9\s]", " ", str(item).upper()).strip(),
                )
                for item in self._obter_itens_do_contrato(contrato_texto)
            ]
            self._cache_itens_normalizados[cache_key] = cache
        return cache


# =======================================================================
# 📊 RELATÓRIO DE KITS (Seção A7 do PLANO_KITS)
# =======================================================================
STATUS_KIT_MOTIVOS = ("SEM_CONTRATO", "SEM_PAI", "TIPO_NAO_KIT", "PAI_INVALIDO")


def _flag_sim(serie):
    """True onde a célula indica "Sim"/True (checkbox ou texto)."""
    def _conv(valor):
        if valor is True:
            return True
        if isinstance(valor, str) and valor.strip().upper() in ("SIM", "S", "TRUE", "1", "YES"):
            return True
        return False
    return serie.map(_conv)


def resumo_kits(df):
    """Contagens de kits por ``KIT_STATUS`` e por motivo, + tombos afetados.

    Usado pelo relatório do lote (UI) e pelo gate diagnóstico. Devolve zeros
    quando não há coluna ``IS_EXTRA_KIT`` ou nenhum kit.
    """
    vazio = {
        "total_kits": 0,
        "por_status": {},
        "por_motivo": {m: 0 for m in STATUS_KIT_MOTIVOS},
        "tombos": [],
    }
    if df is None or getattr(df, "empty", True) or "IS_EXTRA_KIT" not in df.columns:
        return vazio
    kit_mask = _flag_sim(df["IS_EXTRA_KIT"])
    kits = df[kit_mask]
    if kits.empty:
        return vazio
    status = (
        kits["KIT_STATUS"].fillna("SEM_STATUS").astype(str)
        if "KIT_STATUS" in kits.columns
        else pd.Series(["SEM_STATUS"] * len(kits), index=kits.index)
    )
    por_status = {str(k): int(v) for k, v in status.value_counts().items()}
    por_motivo = {m: int((status == m).sum()) for m in STATUS_KIT_MOTIVOS}
    tombos = kits["TOMBO"].astype(str).tolist() if "TOMBO" in kits.columns else []
    return {
        "total_kits": int(len(kits)),
        "por_status": por_status,
        "por_motivo": por_motivo,
        "tombos": tombos,
    }
