# Painel de Automacao de Equipamentos

Aplicacao Streamlit para consultar equipamentos alugados no banco legado, separar os registros por organizacao, vincular contratos e itens de contrato, e salvar lotes validados em arquivos Parquet.

## Visao geral

O app apoia o seguinte fluxo:

1. Carregar os cadastros locais de contratos e itens de contrato em `docs/`.
2. Sincronizar equipamentos ativos do MySQL legado por grupos de orgaos.
3. Exibir os equipamentos nas abas `ALUCOM`, `IP SERVICOS`, `MOREIA` e `AS SISTEMAS`.
4. Permitir filtro por cliente, ID ou tombo.
5. Editar `CONTRATO` e `ITEM_DO_CONTRATO` diretamente na tabela.
6. Preencher campos derivados como `CONTRACT_ID`, descricao, quantidade e evento a partir do dicionario mestre.
7. Usar o botao `Auto-Preencher` para sugerir contratos por similaridade e regras simples.
8. Salvar e travar lotes em `locks_parquet/`, removendo esses equipamentos da fila editavel.
9. Destravar lotes salvos para devolver os registros a edicao.

Equipamentos sem contrato ou sem item tambem podem ser salvos em Parquet. Nesses casos, o lote usa identificadores como `SEMID` e `SEM-CONTRATO` no nome do arquivo.

## Requisitos

- Python 3.11.
- Docker e Docker Compose, caso use a execucao em container.
- Acesso ao banco MySQL legado.
- Arquivos-base em `docs/Contratos.csv` ou `.xlsx` e `docs/itens_de_contratos.csv` ou `.xlsx`.
- Dependencias Python de `requirements.txt`.
- Uma engine Parquet disponivel para o Pandas, como `pyarrow` ou `fastparquet`, para salvar e ler os lotes travados.

## Configuracao

A conexao com os bancos e montada em [`core/database.py`](core/database.py) a partir de variaveis de ambiente carregadas do arquivo `.env` na raiz do projeto. Comece copiando o exemplo seguro:

```bash
cp .env.example .env
```

Configure as variaveis `DB_LEGADO_HOST`, `DB_LEGADO_PORT`, `DB_LEGADO_DATABASE`, `DB_LEGADO_USERNAME` e `DB_LEGADO_PASSWORD` para o banco legado, e `DB_NOVO_HOST`, `DB_NOVO_PORT`, `DB_NOVO_DATABASE`, `DB_NOVO_USERNAME` e `DB_NOVO_PASSWORD` para o banco novo. O arquivo `.env` e ignorado pelo Git; substitua todos os valores de exemplo e mantenha nele as credenciais reais.

Exemplo de configuracao do banco novo local quando o app roda diretamente no host:

```env
DB_NOVO_HOST=localhost
DB_NOVO_PORT=3307
DB_NOVO_DATABASE=controle-interno
DB_NOVO_USERNAME=root
DB_NOVO_PASSWORD=senha-configurada-localmente
```

O endereco depende de onde o app executa e de onde esta o MySQL. O `docker-compose.yml` sobrescreve apenas o host e a porta **dentro do container** via `DB_NOVO_HOST_CONTAINER`/`DB_NOVO_PORT_CONTAINER` (padrao `controle-interno-db:3306`); o `.env` continua valido para execucao direta no host. Para o servidor de testes, defina os overrides com `172.16.0.121`/`3308` (relay). Se o banco estiver em outro servidor, informe um host/porta acessivel a partir do ambiente do app; nao presuma que o nome do servico Compose ou `host.docker.internal` seja valido para um servidor remoto. As credenciais nao precisam mudar entre contextos, a menos que o servidor exija.

```env
DB_NOVO_HOST=banco-novo
DB_NOVO_PORT=3306
DB_NOVO_DATABASE=controle-interno
DB_NOVO_USERNAME=root
DB_NOVO_PASSWORD=senha-configurada-localmente
```

O Compose injeta o `.env` no app e aplica apenas os overrides `DB_NOVO_HOST_CONTAINER`/`DB_NOVO_PORT_CONTAINER` e `DB_LEGADO_HOST_CONTAINER`/`DB_LEGADO_PORT_CONTAINER` (host/porta vistos de dentro do container). Usuario e senha vem sempre do `.env`. Para o banco legado, use igualmente um host e porta acessiveis a partir do ambiente em que o app executa. Por seguranca, prefira usuarios MySQL com permissoes somente de leitura (`leitura_novo`, `leitura_legado`).

## Banco novo local com Docker

O Compose pode subir um MySQL 8.4 separado (`profile standalone-db`) para um banco novo vazio. Configure `DB_NOVO_DATABASE` e `DB_NOVO_PASSWORD` no `.env`; este ultimo define a senha root do servico MySQL. O app usa os cinco parametros `DB_NOVO_*` do mesmo arquivo, mas **dentro do container** o Compose sobrescreve host/porta via `DB_NOVO_HOST_CONTAINER`/`DB_NOVO_PORT_CONTAINER` (padrao `controle-interno-db:3306`). No dia a dia da maquina de desenvolvimento, o app usa o container existente `controle-interno-db` (publicado no host em `localhost:3307`); o servico `banco-novo` deste Compose e apenas para um ambiente isolado.

Coloque o dump SQL em `docker/mysql/init/` antes de subir os containers. Arquivos `.sql`, `.sql.gz` e scripts executaveis nessa pasta sao processados pelo MySQL somente quando o volume do banco e criado pela primeira vez. O banco inicial e `controle-interno` (configuravel por `DB_NOVO_DATABASE` no `.env`). O dump deve criar/importar as tabelas nesse banco.

```bash
mkdir -p docker/mysql/init
cp /caminho/para/seu-dump.sql docker/mysql/init/01-dump.sql
docker compose up --build
```

Para conectar com um cliente MySQL no host, use `localhost:3307`, usuario definido por `DB_NOVO_USERNAME` (no servico local, normalmente `root`) e a senha `DB_NOVO_PASSWORD`. Para reinicializar e importar novamente o dump, pare os containers e remova **somente o volume do banco** com `docker compose down -v`; isso apaga os dados persistidos.

> Dumps sao ignorados pelo Git via `.gitignore`. Evite colocar dados sensiveis sob controle de versao.

## Bancos do servidor de testes na maquina de desenvolvimento

O app do servidor de testes pode ler **os dois bancos** da maquina de desenvolvimento
pelo `db-relay`: o refatorado (`controle-interno`) para contratos e o legado
(`aluguel_legado`) para equipamentos/relatorio. Assim o servidor nao depende do MySQL
local dele para o app e os dois ambientes trabalham com os mesmos dados.

### 1. Na maquina de desenvolvimento

Crie os usuarios somente leitura (o MySQL 8 usa `caching_sha2_password`; o pacote
`cryptography` do `requirements.txt` e necessario para autenticar):

```sql
CREATE USER 'leitura_legado'@'%' IDENTIFIED BY 'senha-forte';
GRANT SELECT ON aluguel_legado.* TO 'leitura_legado'@'%';

CREATE USER 'leitura_novo'@'%' IDENTIFIED BY 'outra-senha-forte';
GRANT SELECT ON `controle-interno`.* TO 'leitura_novo'@'%';
FLUSH PRIVILEGES;
```

No `.env` da maquina de desenvolvimento, informe o IP local usado pelo servidor:

```env
RELAY_BIND=172.16.0.121
RELAY_PORTA=3308
```

```bash
docker compose --profile relatorio-local up -d db-relay
```

O relay usa a rede do host (`network_mode: host`): escuta em `RELAY_BIND:RELAY_PORTA`
(`172.16.0.121:3308`) e encaminha para `RELAY_DESTINO` (padrao `127.0.0.1:3307`, a porta
publicada pelo container `controle-interno-db`). Nao depende da rede Docker
`controle-interno`: se ela for recriada ou a maquina reiniciar, o relay volta a subir
sozinho sem ficar "Up" sem porta.

Para conferir na maquina de desenvolvimento:

```bash
ss -ltnp | grep 3308     # precisa mostrar 172.16.0.121:3308
docker logs --tail 5 equipamentos_db_relay
```

### 2. No servidor de testes

No `.env` do servidor, aponte os dois bancos e o relatorio para o relay da maquina de
desenvolvimento:

```env
DB_NOVO_HOST=172.16.0.121
DB_NOVO_PORT=3308
DB_NOVO_DATABASE=controle-interno
DB_NOVO_USERNAME=leitura_novo
DB_NOVO_PASSWORD=outra-senha-forte

DB_LEGADO_HOST=172.16.0.121
DB_LEGADO_PORT=3308
DB_LEGADO_DATABASE=aluguel_legado
DB_LEGADO_USERNAME=leitura_legado
DB_LEGADO_PASSWORD=senha-forte

DB_RELATORIO_HOST=172.16.0.121
DB_RELATORIO_PORT=3308
DB_RELATORIO_DATABASE=aluguel_legado
DB_RELATORIO_USERNAME=leitura_legado
DB_RELATORIO_PASSWORD=senha-forte

# O Compose sobrescreve host/porta pelo ambiente; aponte os overrides para o dev.
DB_NOVO_HOST_CONTAINER=172.16.0.121
DB_NOVO_PORT_CONTAINER=3308
DB_LEGADO_HOST_CONTAINER=172.16.0.121
DB_LEGADO_PORT_CONTAINER=3308
```

Recrie o container para aplicar o `.env`:

```bash
docker compose up -d --no-build --force-recreate app-automacao
```

A barra lateral passa a exibir `Base do relatorio: 172.16.0.121:3308/aluguel_legado`; a
tela de contratos passa a ler `controle-interno` do mesmo relay. O auto-preenchimento usa
o refatorado; as abas/relatorio usam o legado.

> Consequencia: a maquina de desenvolvimento precisa estar ligada, com o MySQL e o
> `db-relay` no ar, para o servidor ver contratos e equipamentos. Se o relay cair, o
> servidor mostra erro de conexao ao carregar/atualizar; as abas ja carregadas continuam
> no CSV ate o proximo refresh.

Se o app mostrar `(2003, "Can't connect to MySQL server ... Connection refused")`, o relay
nao esta escutando: rode
`docker compose --profile relatorio-local up -d --force-recreate db-relay` na maquina de
desenvolvimento e confirme com `ss -ltnp | grep 3308`.

> A ponte publica o MySQL na rede local. Use usuarios com `SELECT` apenas
> (`leitura_novo`, `leitura_legado`) e restrinja a porta `3308` ao IP do servidor no
> firewall, por exemplo:
> `sudo iptables -I DOCKER-USER -p tcp --dport 3308 ! -s 172.16.0.200 -j DROP`.


## Execucao com Docker

```bash
docker compose up --build
```

O container executa o Streamlit na porta interna `8501`, publicada no host como:

```text
http://localhost:8503
```

Para acompanhar os logs:

```bash
docker compose logs -f app-automacao
```

Para parar:

```bash
docker compose down
```

O volume `.:/app` mantem os CSVs, o cache em `docs/relatorio_banco.csv` e os Parquets em `locks_parquet/` no diretorio local do projeto.

## Execucao local

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

Na execucao local, o Streamlit normalmente fica disponivel em:

```text
http://localhost:8501
```

Se precisar apontar para outro banco sem editar o `.env`, exporte as variaveis antes de iniciar:

```bash
DB_HOST=192.168.1.100 DB_PORT=3307 streamlit run app.py
```

## Como usar

1. Coloque os arquivos-base em `docs/`.
2. Inicie o app.
3. Clique em `Atualizar Relatorio Base` na barra lateral para consultar o banco e recriar `docs/relatorio_banco.csv`.
4. Abra a aba da organizacao desejada.
5. Use o filtro para localizar equipamentos por cliente, ID ou tombo.
6. Preencha ou revise o contrato e o item de contrato.
7. Use `Auto-Preencher` quando quiser aplicar as regras de sugestao.
8. Clique em `Salvar e Travar` para gravar o lote em Parquet.
9. Use a aba `Itens Travados` para destravar um lote e devolve-lo para edicao.

## Banco consultado

A sincronizacao le dados das tabelas:

- `aluguel_equipamentos`;
- `aluguel_movimento_itens`;
- `aluguel_movimento`;
- `aluguel_clientes`.

A consulta considera equipamentos com `situacao_id = 1`, usa o ultimo movimento por equipamento e filtra movimentos, itens de movimento e clientes nao excluidos logicamente. A separacao entre organizacoes usa `orgao_id` e os mapeamentos em [`utils/text_processing.py`](utils/text_processing.py).

Para alterar quais orgaos entram em cada aba, ajuste:

```python
MAPPING_ALUCOM = {...}
MAPPING_IP = {...}
MAPPING_MOREIA = {...}
MAPPING_AS = {...}
```

### Contratos por empresa (aba)

Cada aba representa uma empresa (`ALUCOM`, `IP SERVICOS`, `MOREIA`, `AS SISTEMAS`). Um contrato do banco novo pertence a uma empresa pelo campo `contracts.organization_id`, e so pode ser usado na aba dessa empresa. Isso evita que um cliente homonimo de outra aba receba o contrato errado — por exemplo, um cliente `URBANTECH` da MOREIA herdando o contrato da IP SERVICOS.

- `core/database.py` carrega `con.organization_id AS contract_organization_id`.
- `utils/text_processing.py` mantem `ABA_POR_ORGAO` e `aba_da_organizacao()`.
- `services/dictionary_service.py` monta um dicionario por aba (`construir_dicionarios_por_aba`); o motor de regras, os seletores de contrato/item e o preenchimento de `CONTRACT_ID`/`CONTRACT_ITEM_ID` usam apenas o dicionario da aba.
- Cada grupo de contrato na listagem mostra o numero do contrato (`contracts.number`) antes do nome, no titulo do expander: `📄 11/2022-04 - CONTROLADORIA GERAL`. O numero vem do no do dicionario (`numero`, via `numero_do_contrato`).
- Contratos cujo `organization_id` nao esteja em nenhum `MAPPING` continuam disponiveis em todas as abas, para nao desaparecerem do sistema.
- **Contratos homonimos** (mesmo nome em clientes/municipios diferentes, ex.: `PROCURADORIA GERAL DO MUNICÍPIO` de Barbalha, Tauá, Crato e Juazeiro) ficam como `variantes` dentro do mesmo no. O `CONTRACT_ID`/`CONTRACT_ITEM_ID` e escolhido pela variante cujo municipio casa com o `CLIENTE_NOME` da linha (`selecionar_variante_do_cliente`), e a validacao do item usa os itens daquela variante. Sem municipio identificavel no cliente, vale o no padrao (comportamento legado).
- O titulo do grupo mostra o numero da variante quando as linhas do grupo resolvem para um unico contrato. Nomes homonimos misturados no mesmo grupo ficam sem numero (mostrar um numero unico seria o contrato errado); o vinculo de cada linha continua correto.

Como o casamento mudou, lotes gravados antes desta regra podem continuar com o contrato antigo. Rode `python batch_parquets.py --limpar` (quando aplicavel) ou use a aba `Itens Travados` para destravar e regerar os lotes afetados.

### Classificacao de kit e avulso

A tabela de cada organizacao tem duas colunas marcaveis (`Sim` = marcado), editaveis pelo usuario:

| Coluna | Significado |
| --- | --- |
| `IS_EXTRA_KIT` | O equipamento e um kit ou item extra, fora do escopo do contrato. |
| `IS_AVULSO` | Equipamento vendido avulso. |

Regras aplicadas em `services/dictionary_service.py:aplicar_regras_flags`, chamada por `aplicar_automacao_no_dataframe`:

1. Quando `ITEM_DO_CONTRATO` passa de vazio para preenchido, `IS_EXTRA_KIT` e `IS_AVULSO` viram `Nao` automaticamente.
2. Se depois o usuario mudar `IS_EXTRA_KIT` ou `IS_AVULSO` para `Nao` (vindo de `Sim`), `ITEM_DO_CONTRATO` e `CONTRACT_ITEM_ID` sao apagados (`None`).
3. Quando `IS_AVULSO` esta marcado (`Sim`), `CONTRATO`, `CONTRACT_ID`, `ITEM_DO_CONTRATO` e `CONTRACT_ITEM_ID` ficam `None`: o equipamento permanece apenas vinculado ao cliente (aparece no grupo `SEM CONTRATO DEFINIDO`).

`IS_EXTRA_KIT` nao altera contrato nem item: o kit continua no grupo do proprio contrato, apenas com a caixa marcada. Por isso nao existe mais o painel separado "Extra Itens".

No **Auto-Preencher**, o escudo de kits (`services/rules_engine.py`) só ejeta o contrato quando o match de nome foi fraco (similaridade parcial). Se o contrato casou de forma inequívoca — substring exata do nome ou cobertura total das palavras-chave, sempre respeitando a guarda de município — o kit mantém o contrato, com `ITEM_DO_CONTRATO` vazio. Exemplo: `P M DE BARBALHA/PROCURADORIA GERAL` + estabilizador fica no contrato `PREFEITURA MUNICIPAL DE BARBALHA | PROCURADORIA GERAL DO MUNICÍPIO`, sem item.

As regras 1 e 2 sao de evento e dependem do estado anterior da linha (`df_anterior`). A regra 3 e invariante: vale em qualquer chamada das regras (carga, edicao, batch). Na carga inicial e no batch, sem estado anterior, apenas a regra 1 e aplicada e somente onde a flag ainda esta vazia, para nao sobrescrever classificacoes ja existentes.

### Desempenho do Auto-Preencher

O botao roda o motor apenas nas linhas com `CONTRATO` ou `ITEM_DO_CONTRATO` vazios (as completas voltam inalteradas) e reutiliza caches por execucao:

- contratos: nome/municipios/palavras-chave pre-computados uma vez (`_opcoes_preparadas`);
- regras de contrato dependem so do cliente: resultado cacheado por cliente (`_cache_contrato_cliente`);
- itens e municipios por cliente/contrato cacheados;
- `validar_e_preencher` memoizado por `(contrato, item, cliente)`;
- `MotorDeRegras.processar_dataframe` evita criar um `pd.Series` por linha.

Na base de producao (ALUCOM, ~44,8 mil equipamentos), o auto-preenchimento completo (motor + validacao) leva cerca de 1,5 s; antes levava cerca de 3 minutos (193 s). `normalizar` usa `NFD` + regex de diacriticos (mesmo resultado, mais rapido).

`TIPO_EQUIPAMENTO` nao existe mais na tabela nem nos Parquets.

## Arquivos de entrada

Os arquivos podem ficar em `docs/` ou, por compatibilidade, na raiz do projeto. Quando houver `.xlsx` e `.csv` com o mesmo nome-base, o `.xlsx` tem prioridade.

### Contratos

Nomes aceitos:

1. `docs/Contratos.xlsx`
2. `docs/Contratos.csv`

Colunas principais:

| Coluna | Obrigatoria | Uso |
|---|---|---|
| `CONTRATOS` | Sim | Nome exibido no seletor de contratos |
| `CONTRACT_ID` | Sim | Identificador preenchido automaticamente |
| `CLIENTE` | Nao | Informacao auxiliar |
| `ORGANIZACAO` | Nao | Informacao auxiliar |
| `NUMERO_CONTRATO` | Nao | Informacao auxiliar |
| `NUMERO_MAIS_CONTRATO` | Nao | Informacao auxiliar |

Exemplo:

```csv
CONTRATOS,CLIENTE,ORGANIZACAO,NUMERO_CONTRATO,NUMERO_MAIS_CONTRATO,CONTRACT_ID
ALECE,ASSEMBLEIA LEGISLATIVA DO ESTADO DO CEARA,ALUCOM,97-2025,ALECE - 97-2025,3
```

### Itens de contrato

Nomes aceitos:

1. `docs/itens_de_contratos.xlsx`
2. `docs/itens_de_contratos.csv`

Colunas principais:

| Coluna | Obrigatoria | Uso |
|---|---|---|
| `EVENTO` | Sim | Identificador/versao do item |
| `TIPO_EVENTO` | Nao | Tipo do evento de origem |
| `CONTRATO` | Sim | Nome correspondente a `CONTRATOS` |
| `APELIDO` | Sim | Texto mostrado no seletor de itens |
| `DESCRICAO` | Sim | Descricao preenchida automaticamente |
| `QUANTIDADE` | Sim | Quantidade prevista no contrato |

Exemplo:

```csv
EVENTO,TIPO_EVENTO,CONTRATO,APELIDO,DESCRICAO,QUANTIDADE
6,CADASTRO,ALECE,NOBREAK 700 VA,UPS MAX SECURITY 700VA 115V,30
```

Quando houver mais de um registro para o mesmo contrato e apelido, a aplicacao usa o maior `EVENTO`.

## Arquivos gerados

### Cache do relatorio do banco

Arquivo:

```text
docs/relatorio_banco.csv
```

Ele e recriado ao clicar em `Atualizar Relatorio Base` e usado como cache na inicializacao. Se nao existir, as abas de organizacao ficam vazias ate a primeira sincronizacao.

Colunas gravadas pelo fluxo atual:

```text
id_cliente,nome_cliente,id_equipamento,tombo,nome_equipamentos,orgao_id,deleted_at,aba_origem
```

### Lotes Parquet

Diretorio:

```text
locks_parquet/
```

Cada arquivo representa os equipamentos salvos de um cliente dentro de um grupo de contrato. O nome segue o padrao:

```text
<ORGANIZACAO>__C<CONTRACT_ID>-<CONTRATO>__CLI<CLIENTE_ID>-<CLIENTE>.parquet
```

Exemplo:

```text
ALUCOM__C197-GOVERNO-MUNICIPAL-DE-URUOCA__CLI868-PMURUOCASECEDU.parquet
```

Os trechos textuais sao convertidos para maiusculas, sem acentos, sem caracteres especiais e com espacos trocados por hifens.

Colunas armazenadas:

```text
CLIENTE_ID
CLIENTE_NOME
EQUIPAMENTO_ID
TOMBO
EQUIPAMENTO_NOME
ORGAO_ID
CONTRACT_ID
CONTRATO
ITEM_DO_CONTRATO
IS_EXTRA_KIT
IS_AVULSO
DESCRICAO_ITEM
QUANTIDADE_ITEM_NO_CONTRATO
ID_EVENTO
ORGAO
TRAVADO_EM
```

Enquanto um `EQUIPAMENTO_ID` estiver presente em um Parquet da organizacao, ele nao aparece na tabela editavel dessa mesma organizacao. Ao destravar, o app le o Parquet, remove `ORGAO` e `TRAVADO_EM`, devolve os dados ao estado da tela e exclui o arquivo.

## Estrutura do projeto

```text
.
|-- app.py                      # Entrada Streamlit e composicao das abas
|-- core/
|   `-- database.py             # Conexao, leitura dos CSV/XLSX e consulta SQL
|-- components/
|   |-- organization_tab.py     # Interface das abas de organizacao
|   `-- parquet_tab.py          # Interface de lotes travados
|-- services/
|   |-- dictionary_service.py   # Dicionario mestre, automacao e sincronizacao
|   |-- locking_service.py      # Salvamento, leitura e destravamento de Parquets
|   `-- rules_engine.py         # Regras do Auto-Preencher
|-- utils/
|   `-- text_processing.py      # Normalizacao, slugs e mapeamento de orgaos
|-- docs/                       # Arquivos-base e cache do relatorio
|-- locks_parquet/              # Lotes travados
|-- Dockerfile
|-- docker-compose.yml
`-- requirements.txt
```

## Persistencia e Git

O `.gitignore` ignora `.env`, `locks_parquet/`, arquivos `.parquet`, caches do banco e CSVs gerados. Os CSVs base com nomes `Contratos.csv`, `itens_de_contratos.csv` e `clientes_banco.csv` sao excecoes e podem ser versionados quando fizer sentido.

Mantenha backup externo dos Parquets se eles forem parte do processo operacional, porque a pasta de travas nao deve ser tratada como backup definitivo.

## Solucao de problemas

### O app abre, mas as abas estao vazias

Confirme se `docs/relatorio_banco.csv` existe ou clique em `Atualizar Relatorio Base` para sincronizar com o banco.

### Falha ao conectar no banco

Verifique se:

- o `.env` existe;
- as variaveis `DB_LEGADO_*` e `DB_NOVO_*` correspondentes estao definidas e corretas;
- o MySQL aceita conexoes na porta configurada;
- o host/porta do banco sao alcancaveis a partir do contexto do app (`banco-novo:3306` para o MySQL no Compose, `localhost:3307` a partir do host);
- o firewall permite a conexao.

### Arquivos-base nao aparecem

Confira se os nomes sao exatamente `Contratos` e `itens_de_contratos`, com extensao `.csv` ou `.xlsx`, dentro de `docs/` ou na raiz.

### Erro ao salvar ou ler Parquet

Confirme se:

- a pasta `locks_parquet/` existe;
- o processo tem permissao de escrita nessa pasta;
- ha uma engine Parquet instalada no mesmo ambiente, como `pyarrow` ou `fastparquet`.
