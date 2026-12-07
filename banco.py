"""Banco de dados (SQLite) do robô: canais, posts e envios.

- canais: onde o robô posta. "auto" = recebe os posts automáticos (livros e ofertas).
- posts: tudo que vai ou foi para o ar.
    origem: manual | livro | oferta
    status: fila (automático, sai num horário) | agendado (data marcada) |
            revisar (livro esperando o dono aprovar) |
            postado | cancelado | expirou (Amazon tirou a promo) | erro
- envios: cada vez que um post foi para um canal (guarda o message_id
  para poder apagar depois, à mão ou quando expirar).
"""
import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PASTA = Path(__file__).parent
CONFIG = json.loads((PASTA / "config.json").read_text(encoding="utf-8"))
FUSO = ZoneInfo(CONFIG.get("fuso", "America/Manaus"))
ARQUIVO = PASTA / "robo.db"
_trava = threading.RLock()
_con = sqlite3.connect(ARQUIVO, check_same_thread=False)
_con.row_factory = sqlite3.Row

_con.executescript("""
CREATE TABLE IF NOT EXISTS canais (
    id INTEGER PRIMARY KEY, chat TEXT UNIQUE, nome TEXT,
    auto INTEGER DEFAULT 1, ativo INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY, origem TEXT, asin TEXT, titulo TEXT,
    legenda TEXT, foto TEXT, botoes TEXT, canais TEXT,
    agendado_para TEXT, expira_horas REAL, status TEXT,
    dados TEXT, criado TEXT, erro TEXT);
CREATE TABLE IF NOT EXISTS envios (
    id INTEGER PRIMARY KEY, post_id INTEGER, canal_id INTEGER, chat TEXT,
    message_id INTEGER, enviado_em TEXT, expira_em TEXT, apagado_em TEXT,
    status TEXT DEFAULT 'no_ar');
""")
# Colunas novas dos canais (nicho, o que recebe no automático, @ da assinatura e tags próprias)
_tem = {l[1] for l in _con.execute("PRAGMA table_info(canais)")}
for _col, _tipo in (("nicho", "TEXT DEFAULT ''"), ("recebe", "TEXT DEFAULT 'livro,oferta'"),
                    ("assinatura", "TEXT DEFAULT ''"), ("tags", "TEXT DEFAULT ''"),
                    ("horarios", "TEXT DEFAULT ''"), ("cor_botao", "TEXT DEFAULT ''"),
                    # identidade fixa: o id numérico do Telegram não muda quando o @ muda
                    ("tg_id", "TEXT DEFAULT ''"), ("antigos", "TEXT DEFAULT ''"),
                    # espelho: repete tudo que sai no canal-pai, trocando só o @
                    ("espelho_de", "INTEGER")):
    if _col not in _tem:
        _con.execute(f"ALTER TABLE canais ADD COLUMN {_col} {_tipo}")
_cols_envios = {l[1] for l in _con.execute("PRAGMA table_info(envios)")}
for _col in ("fixado", "cliques", "reacoes"):
    if _col not in _cols_envios:
        _con.execute(f"ALTER TABLE envios ADD COLUMN {_col} INTEGER DEFAULT 0")
# cada clique e cada aviso de reação, para os números do painel e para não contar nada duas vezes
_con.execute("CREATE TABLE IF NOT EXISTS eventos (nome TEXT PRIMARY KEY, tipo TEXT, post_id INTEGER, "
             "canal_id INTEGER, envio_id INTEGER, quando TEXT, valor INTEGER)")
# quantos membros cada canal tinha em cada hora (o gráfico de crescimento do painel)
_con.execute("CREATE TABLE IF NOT EXISTS membros (chat TEXT, nome TEXT, hora TEXT, total INTEGER, "
             "PRIMARY KEY (chat, hora))")
_con.commit()


def agora():
    """Hora local como texto 'AAAA-MM-DD HH:MM' (dá para comparar como texto)."""
    return datetime.now(FUSO).strftime("%Y-%m-%d %H:%M")


def sql(comando, args=(), um=False):
    with _trava:
        cur = _con.execute(comando, args)
        _con.commit()
        if comando.lstrip().upper().startswith(("INSERT",)):
            return cur.lastrowid
        linhas = [dict(l) for l in cur.fetchall()]
        return (linhas[0] if linhas else None) if um else linhas


# ---------- canais ----------
def canais(so_auto=False):
    # espelho não entra sozinho no automático: ele repete o que sai no canal-pai
    filtro = "WHERE ativo=1" + (" AND auto=1 AND espelho_de IS NULL" if so_auto else "")
    return sql(f"SELECT * FROM canais {filtro} ORDER BY id")


def garantir_canal(chat, nome):
    """Põe o canal na tabela se ainda não estiver (sem livros/ofertas e sem automático). Não religa um tirado."""
    if canal_por_chat(chat):  # já está, talvez com outro @
        return
    sql("INSERT OR IGNORE INTO canais (chat, nome, auto, recebe) VALUES (?,?,0,'')", (chat, nome))


def novo_canal(chat, nome, auto=True, tg_id=""):
    """Cadastra o canal. Se ele já existe (mesmo id do Telegram ou um @ antigo dele), não duplica:
    atualiza o @ da linha que já existe e religa."""
    velho = mesmo_canal(chat, tg_id)
    if velho:
        trocar_chat(velho["id"], chat, tg_id)
        if nome and nome != chat:
            sql("UPDATE canais SET nome=? WHERE id=?", (nome, velho["id"]))
        return velho["id"]
    liberar_antigo(chat)
    # canal novo não recebe livros nem ofertas da Amazon até você marcar isso na ficha dele
    sql("INSERT OR IGNORE INTO canais (chat, nome, auto, recebe) VALUES (?,?,?,?)",
        (chat, nome, int(auto), "livro,oferta" if auto else ""))
    sql("UPDATE canais SET ativo=1 WHERE chat=?", (chat,))  # se tinha sido tirado, volta
    if tg_id:
        sql("UPDATE canais SET tg_id=? WHERE chat=?", (str(tg_id), chat))
    return (sql("SELECT id FROM canais WHERE chat=?", (chat,), um=True) or {}).get("id")


def _sem_arroba(chat):
    return (chat or "").strip().lstrip("@").lower()


def canal_por_chat(chat):
    """Acha o canal pelo @ de hoje, por um @ antigo ou pelo id numérico (sem ligar para maiúsculas)."""
    alvo = _sem_arroba(str(chat))
    if not alvo:
        return None
    for c in sql("SELECT * FROM canais ORDER BY ativo DESC, id"):
        if alvo in (_sem_arroba(c["chat"]), _sem_arroba(c.get("tg_id"))):
            return c
    for c in sql("SELECT * FROM canais ORDER BY ativo DESC, id"):
        if alvo in {_sem_arroba(a) for a in (c.get("antigos") or "").split(",")}:
            return c
    return None


def mesmo_canal(chat, tg_id=""):
    """A linha deste canal: pelo id fixo do Telegram, ou pelo @ de hoje (se a linha não tem outro id)."""
    tg_id = str(tg_id or "")
    for c in sql("SELECT * FROM canais ORDER BY ativo DESC, id"):
        if tg_id and str(c.get("tg_id") or "") == tg_id:
            return c
    for c in sql("SELECT * FROM canais ORDER BY ativo DESC, id"):
        if _sem_arroba(c["chat"]) == _sem_arroba(chat) and (not tg_id or str(c.get("tg_id") or "") in ("", tg_id)):
            return c
    return None


def liberar_antigo(chat, menos=None):
    """Um @ que outro canal pegou deixa de valer como "@ antigo" das outras linhas."""
    for c in sql("SELECT id, antigos FROM canais WHERE antigos<>''"):
        if c["id"] == menos:
            continue
        lista = [a for a in c["antigos"].split(",") if a and _sem_arroba(a) != _sem_arroba(chat)]
        if ",".join(lista) != c["antigos"]:
            sql("UPDATE canais SET antigos=? WHERE id=?", (",".join(lista), c["id"]))


def chat_atual(chat):
    """O @ de hoje de um canal que pode ter sido trocado (o config.json guarda o @ antigo)."""
    c = canal_por_chat(chat)
    return c["chat"] if c else chat


def espelhos_de(chat):
    """@ de hoje dos canais ligados como espelho deste canal."""
    c = canal_por_chat(chat)
    if not c:
        return []
    return [e["chat"] for e in sql("SELECT chat FROM canais WHERE espelho_de=? AND ativo=1 ORDER BY id", (c["id"],))]


def trocar_chat(cid, novo, tg_id=""):
    """O canal trocou de @: muda só o endereço e guarda o antigo. Se o novo @ já tinha virado
    outra linha (cadastro repetido), junta as duas nesta, sem perder envios, posts nem espelhos."""
    with _trava:
        c = sql("SELECT * FROM canais WHERE id=?", (cid,), um=True)
        if not c:
            return None
        tg_id = str(tg_id or c.get("tg_id") or "")
        repetidos = []
        for d in sql("SELECT * FROM canais WHERE id<>?", (cid,)):
            outro_id = str(d.get("tg_id") or "")
            if tg_id and outro_id == tg_id:
                repetidos.append(d)
            elif _sem_arroba(d["chat"]) == _sem_arroba(novo):
                if outro_id and tg_id and outro_id != tg_id:  # outro canal que tinha esse @ antes: fica pelo id
                    sql("UPDATE canais SET chat=? WHERE id=?", (outro_id, d["id"]))
                else:
                    repetidos.append(d)
        antigos = [a for a in (c.get("antigos") or "").split(",") if a]
        for d in repetidos:
            sql("UPDATE envios SET canal_id=? WHERE canal_id=?", (cid, d["id"]))
            sql("UPDATE eventos SET canal_id=? WHERE canal_id=?", (cid, d["id"]))
            sql("UPDATE canais SET espelho_de=? WHERE espelho_de=?", (cid, d["id"]))
            for p in sql("SELECT id, canais FROM posts WHERE canais LIKE ?", (f"%{d['id']}%",)):
                try:
                    lista = json.loads(p["canais"] or "[]")
                except ValueError:
                    continue
                if isinstance(lista, list) and d["id"] in lista:
                    lista = list(dict.fromkeys(cid if x == d["id"] else x for x in lista))
                    sql("UPDATE posts SET canais=? WHERE id=?", (json.dumps(lista), p["id"]))
            antigos += [a for a in (d.get("antigos") or "").split(",") if a]
            if _sem_arroba(d["chat"]) != _sem_arroba(novo):
                antigos.append(d["chat"])
            sql("DELETE FROM canais WHERE id=?", (d["id"],))
        if _sem_arroba(c["chat"]) != _sem_arroba(novo):
            antigos.append(c["chat"])
            sql("UPDATE OR IGNORE membros SET chat=? WHERE chat=?", (novo, c["chat"]))
            sql("DELETE FROM membros WHERE chat=?", (c["chat"],))  # sobra só a hora que os dois @ mediram
        antigos = list(dict.fromkeys(a for a in antigos if _sem_arroba(a) != _sem_arroba(novo)))
        assinatura = c.get("assinatura") or ""
        if _sem_arroba(assinatura) in {_sem_arroba(c["chat"]), _sem_arroba(novo)} | {_sem_arroba(a) for a in antigos}:
            assinatura = ""  # era o próprio @: fica vazia e o post assina com o @ de hoje
        liberar_antigo(novo, menos=cid)
        sql("UPDATE canais SET chat=?, tg_id=?, antigos=?, assinatura=?, ativo=1 WHERE id=?",
            (novo, tg_id, ",".join(antigos), assinatura, cid))
        if c.get("espelho_de") == cid:
            sql("UPDATE canais SET espelho_de=NULL WHERE id=?", (cid,))
        return sql("SELECT * FROM canais WHERE id=?", (cid,), um=True)


CAMPOS_CANAL = ("nome", "auto", "nicho", "recebe", "assinatura", "tags", "horarios", "cor_botao", "espelho_de")
CORES_BOTAO = ("primary", "success", "danger")  # azul, verde, vermelho


def mudar_canal(cid, **campos):
    campos = {k: v for k, v in campos.items() if k in CAMPOS_CANAL}
    if campos:
        sets = ", ".join(f"{k}=?" for k in campos)
        sql(f"UPDATE canais SET {sets} WHERE id=?", (*campos.values(), cid))


# ---------- posts ----------
def novo_post(origem, legenda, foto="", botoes=None, canais_ids=None, agendado_para=None,
              expira_horas=None, status="fila", asin="", titulo="", dados=None):
    return sql(
        "INSERT INTO posts (origem, asin, titulo, legenda, foto, botoes, canais, agendado_para,"
        " expira_horas, status, dados, criado) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (origem, asin, titulo, legenda, foto, json.dumps(botoes or []),
         json.dumps(canais_ids) if canais_ids else None, agendado_para, expira_horas,
         status, json.dumps(dados or {}, ensure_ascii=False), agora()))


def post(pid):
    p = sql("SELECT * FROM posts WHERE id=?", (pid,), um=True)
    return _abrir(p) if p else None


def _abrir(p):
    p["botoes"] = json.loads(p["botoes"] or "[]")
    p["canais"] = json.loads(p["canais"]) if p["canais"] else None
    p["dados"] = json.loads(p["dados"] or "{}")
    return p


def posts(status=None, limite=None):
    if status:
        limite = limite or 5000  # a fila inteira: livro antigo não some mais sozinho
        marcas = ",".join("?" * len(status))
        linhas = sql(f"SELECT * FROM posts WHERE status IN ({marcas}) ORDER BY "
                     "COALESCE(agendado_para, criado), id LIMIT ?", (*status, limite))
    else:
        linhas = sql("SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limite or 200,))
    return [_abrir(p) for p in linhas]


def mudar_post(pid, **campos):
    for chave in ("botoes", "canais", "dados"):
        if chave in campos and not isinstance(campos[chave], str) and campos[chave] is not None:
            campos[chave] = json.dumps(campos[chave], ensure_ascii=False)
    sets = ", ".join(f"{k}=?" for k in campos)
    sql(f"UPDATE posts SET {sets} WHERE id=?", (*campos.values(), pid))


def asins_conhecidos():
    return {l["asin"] for l in sql("SELECT asin FROM posts WHERE asin != ''")}


# ---------- envios ----------
def novo_envio(post_id, canal, message_id, expira_em):
    return sql("INSERT INTO envios (post_id, canal_id, chat, message_id, enviado_em, expira_em)"
               " VALUES (?,?,?,?,?,?)", (post_id, canal["id"], canal["chat"], message_id, agora(), expira_em))


def envios_no_ar(limite=300):
    return sql("SELECT e.*, p.titulo, p.origem, c.nome AS canal_nome FROM envios e "
               "LEFT JOIN posts p ON p.id=e.post_id LEFT JOIN canais c ON c.id=e.canal_id "
               "WHERE e.status='no_ar' ORDER BY e.id DESC LIMIT ?", (limite,))


def envios_do_post(pid):
    """Envios de um post que ainda estão no ar (um por canal)."""
    return sql("SELECT e.*, c.nome AS canal_nome FROM envios e LEFT JOIN canais c ON c.id=e.canal_id "
               "WHERE e.post_id=? AND e.status='no_ar' ORDER BY e.id", (pid,))


def envios_vencidos():
    return sql("SELECT * FROM envios WHERE status='no_ar' AND expira_em IS NOT NULL AND expira_em <= ?",
               (agora(),))


def marcar_envio(eid, status):
    sql("UPDATE envios SET status=?, apagado_em=? WHERE id=?", (status, agora(), eid))


# ---------- membros (crescimento) ----------
def anotar_membros(chat, nome, hora, total):
    sql("INSERT OR REPLACE INTO membros (chat, nome, hora, total) VALUES (?,?,?,?)", (chat, nome, hora, total))


def membros_desde(hora):
    return sql("SELECT chat, nome, hora, total FROM membros WHERE hora >= ? ORDER BY chat, hora", (hora,))
