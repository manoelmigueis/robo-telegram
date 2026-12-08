"""Painel do robô na nuvem (Vercel), aberto 24 horas, com o PC desligado.

- Para MOSTRAR: baixa do GitHub o código e os dados do robô (robo.db, estado.json...) e usa as
  mesmas funções do painel do PC (painel.py). Sempre a versão mais nova do GitHub.
- Para FAZER (postar, cancelar, mudar canal, ajustes...): deixa o pedido na fila (ramo "painel-respostas",
  pasta pedidos/) e chama o GitHub Actions (bot.yml). Ele roda o painel.py de verdade, atende todos os
  pedidos da fila e guarda as respostas em respostas/. A página espera a resposta. Assim nenhum clique
  se perde, mesmo quando o GitHub descarta uma chamada repetida.

Senhas aqui: só o "resumo" da senha do painel (PAINEL_HASH) e uma chave de sessão própria
(SESSAO_SEGREDO). O token do robô do Telegram NÃO fica aqui.
"""
import base64
import hashlib
import hmac
import importlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

REPO = os.environ.get("REPO", "manoelmigueis/robo-telegram")
PASTA = Path("/tmp/robo")
ARQUIVOS = ["banco.py", "metricas.py", "postador.py", "escritor.py", "ingles.py", "renda.py", "central.py", "painel.py",
            "painel.html", "config.json", "robo.db", "estado.json", "ingles/posts.json", "ingles/estado.json",
            "renda/posts.json", "renda/estado.json", "cursos.py", "cursos/estado.json",
            "prompts.py", "prompts/posts.json", "prompts/estado.json", "prompts/ESTILO.md", "alvos.py"]
# chave pública do Telegram para conferir a assinatura do Mini App sem precisar do token do robô
TELEGRAM_CHAVE = "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242a"

# o que mexe na fila de livros espera o robô de postar terminar
ESCREVE = ("/api/posts", "/api/envios/", "/api/apagar-link", "/api/canais", "/api/ajustes", "/api/alvos/postar")
NAVEGADOR = re.compile(r"^/api/(criar/amazon|posts/\d+/agora|alvos/postar|central/renda/(criar|noticia))$")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_trava = threading.Lock()
_cache = {"sha": None, "olhado": 0.0, "painel": None}


# ---------- GitHub ----------
def github(caminho, metodo="GET", corpo=None, bruto=False):
    req = urllib.request.Request(
        f"https://api.github.com{caminho}", method=metodo,
        data=json.dumps(corpo).encode() if corpo is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "User-Agent": "painel-robo",
                 "Accept": "application/vnd.github.raw" if bruto else "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        dados = r.read()
        return dados if bruto else (json.loads(dados) if dados else {})


def ramo_por(caminho, conteudo, mensagem):
    """Grava um arquivo no ramo painel-respostas (tenta de novo se outro gravou junto)."""
    for tentativa in range(4):
        try:
            return github(f"/repos/{REPO}/contents/{caminho}", "PUT", {
                "message": mensagem, "branch": "painel-respostas",
                "content": base64.b64encode(conteudo).decode()})
        except urllib.error.HTTPError as e:
            if e.code not in (409, 422) or tentativa == 3:
                raise
            time.sleep(1 + tentativa)


def chamar_nuvem(rid, grupo, navegador):
    github(f"/repos/{REPO}/dispatches", "POST", {"event_type": "telegram", "client_payload": {
        "painel": {"id": rid}, "grupo": grupo, "navegador": navegador}})


def baixar(sha, arquivo):
    url = f"https://raw.githubusercontent.com/{REPO}/{sha}/{arquivo}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "painel-robo"}), timeout=20) as r:
        destino = PASTA / arquivo
        destino.parent.mkdir(parents=True, exist_ok=True)
        temp = destino.with_name(destino.name + ".novo")
        temp.write_bytes(r.read())
        os.replace(temp, destino)


def painel():
    """O painel.py do PC, com os dados mais novos do GitHub (confere a cada 10 segundos)."""
    with _trava:
        if _cache["painel"] and time.time() - _cache["olhado"] < 10:
            return _cache["painel"]
        sha = github(f"/repos/{REPO}/commits/main")["sha"]
        _cache["olhado"] = time.time()
        if sha != _cache["sha"] or not _cache["painel"]:
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(lambda a: baixar(sha, a), ARQUIVOS))
            os.environ.setdefault("PAINEL_SENHA", "nuvem")  # o painel.py não cria .env
            if str(PASTA) not in sys.path:
                sys.path.insert(0, str(PASTA))
            for nome in ("painel", "ingles", "postador", "escritor", "banco", "metricas", "central", "renda", "cursos", "prompts", "alvos"):
                sys.modules.pop(nome, None)
            _cache["painel"] = importlib.import_module("painel")
            _cache["sha"] = sha
        return _cache["painel"]


# ---------- acesso ----------
def sessao():
    return hmac.new(os.environ["SESSAO_SEGREDO"].encode(), b"painel-nuvem", hashlib.sha256).hexdigest()


def autorizado(request):
    chave = request.headers.get("x-painel") or request.cookies.get("painel", "")
    return bool(chave) and hmac.compare_digest(chave, sessao())


def entrou(request):
    r = JSONResponse({"ok": True, "token": sessao()})
    r.set_cookie("painel", sessao(), max_age=60 * 60 * 24 * 60, httponly=True, samesite="none", secure=True)
    return r


def assinatura_telegram_ok(campos):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    assinatura = campos.get("signature", "")
    if not assinatura:
        return False
    texto = f"{os.environ['BOT_ID']}:WebAppData\n" + "\n".join(
        f"{k}={v}" for k, v in sorted(campos.items()) if k not in ("hash", "signature"))
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(TELEGRAM_CHAVE)).verify(
            base64.urlsafe_b64decode(assinatura + "=" * (-len(assinatura) % 4)), texto.encode())
        return True
    except Exception:
        return False


@app.middleware("http")
async def exigir_senha(request: Request, chamar):
    livre = request.url.path in ("/", "/api/login", "/api/login-telegram") or not request.url.path.startswith("/api")
    if not livre and not autorizado(request):
        return JSONResponse({"erro": "Entre com a senha."}, status_code=401)
    return await chamar(request)


@app.get("/")
def pagina():
    html = (PASTA / "painel.html").read_text(encoding="utf-8") if painel() else ""
    return HTMLResponse(html, headers={"Cache-Control": "no-store, max-age=0"})


@app.post("/api/login")
async def login(request: Request):
    senha = str((await request.json()).get("senha", "")).strip()
    resumo = hashlib.sha256(hmac.new(senha.encode(), b"painel", hashlib.sha256).hexdigest().encode()).hexdigest()
    if not hmac.compare_digest(resumo, os.environ["PAINEL_HASH"]):
        time.sleep(1.5)  # freia quem tenta adivinhar a senha
        return JSONResponse({"erro": "Senha errada."}, status_code=401)
    return entrou(request)


@app.post("/api/login-telegram")
async def login_telegram(request: Request):
    campos = dict(parse_qsl((await request.json()).get("initData", ""), keep_blank_values=True))
    if not assinatura_telegram_ok(campos):
        return JSONResponse({"erro": "Não consegui confirmar que é você."}, status_code=401)
    if time.time() - int(campos.get("auth_date", 0)) > 24 * 3600:
        return JSONResponse({"erro": "Abra o painel de novo pelo robô."}, status_code=401)
    if str(json.loads(campos.get("user", "{}")).get("id")) != os.environ.get("ADMIN_ID"):
        return JSONResponse({"erro": "Este painel é só do dono do robô."}, status_code=403)
    return entrou(request)


# ---------- mostrar ----------
@app.get("/api/resumo")
def resumo():
    dados = painel().resumo()
    dados["ajustes"]["nuvem"] = True
    return dados


@app.get("/api/ingles")
def ingles():
    return painel().ingles_resumo()


@app.get("/api/ingles/img/{nome}")
def ingles_img(nome: str):
    if not re.fullmatch(r"[\w.-]+", nome):
        return JSONResponse({"erro": "Imagem não encontrada."}, status_code=404)
    return RedirectResponse(f"https://raw.githubusercontent.com/{REPO}/main/ingles/img/{nome}")


@app.get("/api/cursos")
def cursos_lista():
    return painel().cursos_lista()


@app.get("/api/alvos")
def alvos_lista():
    return painel().alvos_lista()


@app.get("/api/crescimento")
def crescimento(dias: int = 30):
    return painel().crescimento(dias)


@app.get("/api/central/{nicho}")
def central_resumo(nicho: str):
    if nicho not in ("ingles", "renda", "prompts"):
        return JSONResponse({"erro": "Esse canal não existe."}, status_code=404)
    return painel().central_resumo(nicho)


@app.get("/api/central/{nicho}/img/{nome}")
def central_img(nicho: str, nome: str):
    if nicho not in ("ingles", "renda", "prompts") or not re.fullmatch(r"[\w.-]+", nome):
        return JSONResponse({"erro": "Imagem não encontrada."}, status_code=404)
    return RedirectResponse(f"https://raw.githubusercontent.com/{REPO}/main/{nicho}/img/{nome}")


@app.get("/api/resposta/{rid}")
def resposta(rid: str):
    if not re.fullmatch(r"[a-f0-9]{32}", rid):
        return JSONResponse({"erro": "Pedido não existe."}, status_code=404)
    try:
        return json.loads(github(f"/repos/{REPO}/contents/respostas/{rid}.json?ref=painel-respostas", bruto=True))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    try:  # andamento da postagem, canal por canal (o robô grava enquanto posta)
        progresso = json.loads(github(f"/repos/{REPO}/contents/progresso/{rid}.json?ref=painel-respostas", bruto=True))
    except Exception:
        progresso = None
    return {"pronto": False, "progresso": progresso, "ocupado": [] if progresso else ocupado()}


_ocupado = {"quando": 0.0, "lista": []}


def ocupado():
    """O que está rodando na nuvem agora (o pedido espera a vez atrás disso). Guardado por 15 segundos."""
    if time.time() - _ocupado["quando"] > 15:
        try:
            runs = github(f"/repos/{REPO}/actions/runs?status=in_progress&per_page=20").get("workflow_runs", [])
            _ocupado["lista"] = [{"nome": r.get("name"), "desde": r.get("run_started_at")} for r in runs]
        except Exception:
            _ocupado["lista"] = []
        _ocupado["quando"] = time.time()
    return _ocupado["lista"]


# ---------- fazer (no GitHub Actions) ----------
def guardar_foto(arquivo):
    ext = Path(arquivo.filename or "").suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov", ".webm", ".m4v"):
        raise ValueError("Use foto (JPG, PNG, WEBP), GIF ou vídeo MP4.")
    caminho = f"uploads/{uuid.uuid4().hex}{ext}"
    return caminho, ext


@app.post("/api/empurrar/{rid}")
def empurrar(rid: str):
    """A página esperou demais: chama a nuvem de novo para atender a fila (não repete nada já feito)."""
    if not re.fullmatch(r"[a-f0-9]{32}", rid):
        return JSONResponse({"erro": "Pedido não existe."}, status_code=404)
    try:
        dados = json.loads(github(f"/repos/{REPO}/contents/pedidos/{rid}.json?ref=painel-respostas", bruto=True))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": True}
        raise
    chamar_nuvem(rid, dados.get("grupo", "robo"), bool(dados.get("navegador")))
    return {"ok": True}


@app.post("/api/{resto:path}")
async def fazer(resto: str, request: Request):
    caminho = "/api/" + resto
    rid = uuid.uuid4().hex
    pedido = {"id": rid, "caminho": caminho}
    if request.headers.get("content-type", "").startswith("multipart/"):
        form = await request.form()
        campos = {k: v for k, v in form.items() if isinstance(v, str)}
        foto = form.get("foto")
        if foto is not None and not isinstance(foto, str) and foto.filename:
            try:
                arquivo, _ = guardar_foto(foto)
            except ValueError as x:
                return JSONResponse({"erro": str(x)}, status_code=400)
            conteudo = await foto.read()
            if len(conteudo) > 10 * 1024 * 1024:
                return JSONResponse({"erro": "Arquivo grande demais (máximo 4 MB)."}, status_code=400)
            github(f"/repos/{REPO}/contents/{arquivo}", "PUT", {
                "message": "painel: mídia de post", "content": base64.b64encode(conteudo).decode(), "branch": "main"})
            campos["foto_url"] = arquivo
        pedido["form"] = campos
    else:
        try:
            pedido["corpo"] = await request.json()
        except Exception:
            pedido["corpo"] = {}
    grupo = "robo" if caminho.startswith(ESCREVE) else "solto"
    navegador = bool(NAVEGADOR.match(caminho))
    try:
        ramo_por(f"pedidos/{rid}.json", json.dumps(
            {"pedido": pedido, "grupo": grupo, "navegador": navegador}, ensure_ascii=False).encode(), "painel: pedido")
        chamar_nuvem(rid, grupo, navegador)
    except Exception as erro:
        detalhe = erro.read().decode()[:300] if hasattr(erro, "read") else ""
        print(f"[painel] GitHub recusou: {erro} {detalhe}")
        return JSONResponse({"erro": "A nuvem não respondeu. Tente de novo."}, status_code=502)
    return {"ok": True, "espera": rid}


# ---------- MCP: qualquer IA (ChatGPT, Claude...) cria e posta pelo robô ----------
# Endereço secreto: /mcp/<chave>. A chave sai do SESSAO_SEGREDO; quem está logado vê o link em /api/mcp-link.
# Fala MCP "Streamable HTTP" sem estado: cada POST traz uma mensagem JSON-RPC e volta JSON.
MCP_VERSOES = ("2025-06-18", "2025-03-26", "2024-11-05")


def mcp_chave():
    return hmac.new(os.environ["SESSAO_SEGREDO"].encode(), b"mcp", hashlib.sha256).hexdigest()[:32]


@app.get("/api/mcp-link")
def mcp_link(request: Request):
    return {"ok": True, "url": f"https://{request.url.hostname}/mcp/{mcp_chave()}"}


MCP_FERRAMENTAS = [
    {"name": "listar_canais",
     "description": "Lista os canais do Telegram do robô (id, @, nome, se está ativo e se é espelho de outro). "
                    "Use os ids daqui em criar_post.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"title": "Ver canais", "readOnlyHint": True}},
    {"name": "ver_agendados",
     "description": "Mostra os posts manuais agendados que ainda não saíram (id, hora, título, canais).",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"title": "Ver agendados", "readOnlyHint": True}},
    {"name": "criar_post",
     "description": (
         "Cria um post nos canais do Telegram. Mostre o texto final e os canais ao usuário e só chame depois que ele "
         "aprovar. Formatação do texto: **negrito**, __itálico__, ~~riscado~~, [texto](https://link). "
         "Sem foto: até 4096 letras; com foto ou vídeo: até 1024. Imagem gerada ou anexada na conversa vai no campo foto. "
         "modo 'agora' publica na hora; 'agendar' publica em 'quando'; 'fila' entra na fila automática."),
     "inputSchema": {"type": "object", "required": ["texto", "canais", "modo"], "properties": {
         "texto": {"type": "string", "description": "Texto do post."},
         "canais": {"type": "array", "items": {"type": "integer"}, "minItems": 1,
                    "description": "Ids dos canais (veja listar_canais)."},
         "modo": {"type": "string", "enum": ["agora", "agendar", "fila"]},
         "quando": {"type": "string", "description": "Só no modo agendar: 'AAAA-MM-DD HH:MM', horário de Manaus."},
         "foto": {"type": "object", "description": "Imagem ou vídeo anexado ou gerado na conversa (opcional).",
                  "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"}}},
         "foto_url": {"type": "string", "description": "Link https de uma foto, GIF ou vídeo MP4 (opcional)."},
         "foto_base64": {"type": "string", "description": "Foto em base64, só para imagens pequenas (opcional)."},
         "botao_texto": {"type": "string", "description": "Texto do botão embaixo do post (opcional)."},
         "botao_url": {"type": "string", "description": "Link https do botão (opcional)."}}},
     "annotations": {"title": "Criar post", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
     "_meta": {"openai/fileParams": ["foto"]}},
    {"name": "cancelar_post",
     "description": "Cancela um post agendado ou na fila, pelo id (veja ver_agendados).",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}},
     "annotations": {"title": "Cancelar post", "readOnlyHint": False, "destructiveHint": True}},
    {"name": "ver_pedido",
     "description": "Confere o resultado de um pedido que demorou (use o código que criar_post ou cancelar_post devolveu).",
     "inputSchema": {"type": "object", "required": ["codigo"], "properties": {"codigo": {"type": "string"}}},
     "annotations": {"title": "Ver pedido", "readOnlyHint": True}},
]


MCP_TIPOS = ((b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF8", ".gif"))


def mcp_tipo(dados):
    for inicio, ext in MCP_TIPOS:
        if dados.startswith(inicio):
            return ext
    if dados[:4] == b"RIFF" and dados[8:12] == b"WEBP":
        return ".webp"
    if dados[4:8] == b"ftyp":
        return ".mp4"
    raise ValueError("O arquivo não é foto (PNG, JPG, WEBP), GIF nem vídeo MP4.")


def mcp_guardar_midia(a):
    """Foto anexada/gerada na conversa, link ou base64 -> cópia em uploads/ no GitHub (vale até a hora do post)."""
    arquivo = a.get("foto") if isinstance(a.get("foto"), dict) else {}
    link = str(arquivo.get("download_url") or a.get("foto_url") or "").strip()
    b64 = str(a.get("foto_base64") or "").strip()
    if not link and not b64:
        return ""
    if link:
        if not link.startswith("https://"):
            raise ValueError("O link da foto precisa começar com https://")
        try:
            with urllib.request.urlopen(urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=25) as r:
                dados = r.read(20 * 1024 * 1024 + 1)
        except Exception as e:
            raise ValueError(f"Não consegui baixar a foto ({type(e).__name__}).")
    else:
        try:
            dados = base64.b64decode(b64.split(",", 1)[-1], validate=False)
        except Exception:
            raise ValueError("A foto em base64 veio quebrada.")
    if len(dados) > 20 * 1024 * 1024:
        raise ValueError("Arquivo grande demais (máximo 20 MB).")
    caminho = f"uploads/{uuid.uuid4().hex}{mcp_tipo(dados)}"
    github(f"/repos/{REPO}/contents/{caminho}", "PUT", {
        "message": "mcp: mídia de post", "content": base64.b64encode(dados).decode(), "branch": "main"})
    return caminho


def mcp_resultado(rid, espera=50):
    """Espera a nuvem (GitHub Actions) atender o pedido; devolve o texto da resposta ou None se demorar."""
    fim = time.time() + espera
    while True:
        try:
            r = json.loads(github(f"/repos/{REPO}/contents/respostas/{rid}.json?ref=painel-respostas", bruto=True))
            j = r.get("json") or {}
            texto = j.get("msg") or j.get("erro") or j.get("detail") or json.dumps(j, ensure_ascii=False)
            return (r.get("status", 200) < 400), str(texto)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        if time.time() > fim:
            return None
        time.sleep(4)


def mcp_pedir(caminho, form):
    rid = uuid.uuid4().hex
    grupo = "robo" if caminho.startswith(ESCREVE) else "solto"
    ramo_por(f"pedidos/{rid}.json", json.dumps({"pedido": {"id": rid, "caminho": caminho, "form": form},
                                                "grupo": grupo, "navegador": False}, ensure_ascii=False).encode(),
             "painel: pedido (mcp)")
    chamar_nuvem(rid, grupo, False)
    r = mcp_resultado(rid)
    if r is None:
        return True, f"Pedido enviado, a nuvem ainda está atendendo. Confira em 1 minuto com ver_pedido, código {rid}."
    return r


def mcp_ferramenta(nome, a):
    if nome == "listar_canais":
        canais = [{k: c.get(k) for k in ("id", "chat", "nome", "ativo", "nicho", "espelho_de")}
                  for c in painel().resumo()["canais"]]
        return True, json.dumps(canais, ensure_ascii=False)
    if nome == "ver_agendados":
        itens = [{"id": p["id"], "quando": p.get("agendado_para"), "titulo": p.get("titulo"), "canais": p.get("canais")}
                 for p in painel().resumo()["agendados"] if p.get("origem") == "manual"]
        return True, json.dumps(itens, ensure_ascii=False) if itens else "Nenhum post manual agendado."
    if nome == "criar_post":
        canais = [int(c) for c in a.get("canais") or []]
        if not str(a.get("texto", "")).strip() or not canais:
            return False, "Faltou o texto ou os canais."
        modo = a.get("modo") if a.get("modo") in ("agora", "agendar", "fila") else "agendar"
        try:
            foto = mcp_guardar_midia(a)
        except ValueError as x:
            return False, str(x)
        return mcp_pedir("/api/posts", {
            "texto": str(a["texto"]), "canais": ",".join(map(str, canais)), "modo": modo,
            "quando": str(a.get("quando", "")).strip().replace(" ", "T"), "foto_url": foto,
            "botao_texto": str(a.get("botao_texto", "")), "botao_url": str(a.get("botao_url", ""))})
    if nome == "cancelar_post":
        return mcp_pedir(f"/api/posts/{int(a['id'])}/cancelar", {})
    if nome == "ver_pedido":
        rid = str(a.get("codigo", ""))
        if not re.fullmatch(r"[a-f0-9]{32}", rid):
            return False, "Código inválido."
        r = mcp_resultado(rid, espera=0)
        return r if r is not None else (True, "Ainda não terminou. Confira de novo em 1 minuto.")
    return False, f"Ferramenta desconhecida: {nome}"


def mcp_responder(m):
    metodo, mid = m.get("method"), m.get("id")
    if mid is None:  # notificação: não tem resposta
        return None
    if metodo == "initialize":
        pedida = (m.get("params") or {}).get("protocolVersion")
        resultado = {"protocolVersion": pedida if pedida in MCP_VERSOES else MCP_VERSOES[0],
                     "capabilities": {"tools": {}},
                     "serverInfo": {"name": "robo-telegram", "version": "1.0"},
                     "instructions": "Cria e agenda posts nos canais do Telegram do Manoel. Comece por listar_canais. "
                                     "Sempre mostre o post e peça OK antes de criar_post."}
    elif metodo == "ping":
        resultado = {}
    elif metodo == "tools/list":
        resultado = {"tools": MCP_FERRAMENTAS}
    elif metodo == "tools/call":
        p = m.get("params") or {}
        try:
            ok, texto = mcp_ferramenta(p.get("name"), p.get("arguments") or {})
        except Exception as e:
            print(f"[mcp] erro em {p.get('name')}: {e}")
            ok, texto = False, f"Deu erro ({type(e).__name__}). Tente de novo."
        resultado = {"content": [{"type": "text", "text": texto}], "isError": not ok}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Método desconhecido: {metodo}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": resultado}


@app.post("/mcp/{chave}")
async def mcp(chave: str, request: Request):
    if not hmac.compare_digest(chave, mcp_chave()):
        return JSONResponse({"erro": "Endereço errado."}, status_code=404)
    try:
        corpo = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido"}},
                            status_code=400)
    if isinstance(corpo, list):
        respostas = [r for r in map(mcp_responder, corpo) if r]
        return JSONResponse(respostas) if respostas else Response(status_code=202)
    r = mcp_responder(corpo)
    return JSONResponse(r) if r else Response(status_code=202)


@app.get("/mcp/{chave}")
def mcp_get(chave: str):
    return Response(status_code=405, headers={"Allow": "POST"})
