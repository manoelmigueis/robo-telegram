"""Painel de administração + motor do robô, num programa só.

Ligar:  python painel.py
Abrir:  http://localhost:8800   (senha: PAINEL_SENHA no arquivo .env)
"""
import asyncio
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

import uvicorn
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

import banco
import metricas
import postador

PASTA = Path(__file__).parent
UPLOADS = PASTA / "uploads"
UPLOADS.mkdir(exist_ok=True)
postador.carregar_env()

if not os.environ.get("PAINEL_SENHA"):
    senha = secrets.token_urlsafe(9)
    with open(PASTA / ".env", "a", encoding="utf-8") as f:
        f.write(f"\n# Senha do painel (pode trocar)\nPAINEL_SENHA={senha}\n")
    os.environ["PAINEL_SENHA"] = senha

TOKEN = hmac.new(os.environ["PAINEL_SENHA"].encode(), b"painel", hashlib.sha256).hexdigest()
app = FastAPI(docs_url=None, redoc_url=None)


@app.middleware("http")
async def exigir_senha(request: Request, chamar):
    livre = request.url.path in ("/", "/api/login", "/api/login-telegram") or not request.url.path.startswith("/api")
    chave = request.headers.get("x-painel") or request.cookies.get("painel", "")
    if not livre and not hmac.compare_digest(chave, TOKEN):
        return JSONResponse({"erro": "Entre com a senha."}, status_code=401)
    return await chamar(request)


def _cookie(r, request):
    https = request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
    r.set_cookie("painel", TOKEN, max_age=60 * 60 * 24 * 60, httponly=True,
                 samesite="none" if https else "strict", secure=https)
    return r


def erro(texto, codigo=400):
    raise HTTPException(codigo, texto)


@app.exception_handler(HTTPException)
async def mostrar_erro(_, e):
    return JSONResponse({"erro": e.detail}, status_code=e.status_code)


@app.exception_handler(Exception)
async def erro_inesperado(request, e):
    """Erro que ninguém previu: o motivo completo vai para o log; para a página, só o tipo do erro."""
    import traceback
    print(f"[painel] erro em {request.url.path}:\n{''.join(traceback.format_exception(e))}", flush=True)
    return JSONResponse({"erro": f"Deu erro aqui dentro ({type(e).__name__}). Tente de novo."}, status_code=500)


# ---------- páginas ----------
@app.get("/")
def pagina():
    # sem cache: o navegador e o Telegram sempre pegam a versão nova do painel
    return FileResponse(PASTA / "painel.html", headers={"Cache-Control": "no-store, max-age=0"})


@app.post("/api/login")
async def login(request: Request):
    dados = await request.json()
    if not hmac.compare_digest(str(dados.get("senha", "")).strip(), os.environ["PAINEL_SENHA"].strip()):
        await asyncio.sleep(1.5)  # freia quem tenta adivinhar a senha
        erro("Senha errada.", 401)
    return _cookie(JSONResponse({"ok": True, "token": TOKEN}), request)


@app.post("/api/login-telegram")
async def login_telegram(request: Request):
    """Entrada sem senha quando o painel abre dentro do Telegram (Mini App).
    Confere a assinatura do Telegram e se quem abriu é o dono do robô."""
    init = (await request.json()).get("initData", "")
    campos = dict(parse_qsl(init, keep_blank_values=True))
    recebido = campos.pop("hash", "")
    texto = "\n".join(f"{k}={v}" for k, v in sorted(campos.items()))
    segredo = hmac.new(b"WebAppData", os.environ["TELEGRAM_BOT_TOKEN"].encode(), hashlib.sha256).digest()
    certo = hmac.new(segredo, texto.encode(), hashlib.sha256).hexdigest()
    if not recebido or not hmac.compare_digest(certo, recebido):
        erro("Não consegui confirmar que é você.", 401)
    if time.time() - int(campos.get("auth_date", 0)) > 24 * 3600:
        erro("Abra o painel de novo pelo robô.", 401)
    usuario = json.loads(campos.get("user", "{}"))
    if usuario.get("id") != postador.estado().get("admin"):
        erro("Este painel é só do dono do robô.", 403)
    return _cookie(JSONResponse({"ok": True, "token": TOKEN}), request)


def _entradas():
    """Quantas pessoas entraram nos canais pelo convite de cada anúncio: {post_id: total}."""
    return {r["post_id"]: r["n"] for r in banco.sql(
        "SELECT post_id, COUNT(*) n FROM eventos WHERE tipo='entrada' GROUP BY post_id")}


def lotes():
    """Posts escritos por você (um texto em vários canais): os agendados e os que estão no ar."""
    nomes = {c["id"]: c["nome"] for c in banco.canais()}
    entradas = _entradas()
    saida = []
    for p in banco.posts(limite=200):
        if p["origem"] != "manual" or p["status"] not in ("agendado", "postado", "publicando", "erro"):
            continue
        no_ar = banco.envios_do_post(p["id"])
        if p["status"] != "agendado" and not no_ar:
            continue
        botao = (p["botoes"] or [[{}]])[0][0] if p["botoes"] else {}
        saida.append({
            "id": p["id"], "titulo": p["titulo"], "status": p["status"], "erro": p.get("erro"),
            "agendado_para": p["agendado_para"], "saida_em": (p["dados"] or {}).get("saida_em")
            or (no_ar[0]["expira_em"] if no_ar else None),
            "fixar": bool((p["dados"] or {}).get("fixar")), "fixados": sum(1 for e in no_ar if e.get("fixado")),
            "texto": para_editor(p["legenda"]), "botao_texto": botao.get("text", ""), "botao_url": botao.get("url", ""), "botao_cor": botao.get("style", ""),
            "foto": p["foto"] if str(p["foto"] or "").startswith("http") else "",
            "canais": [e["canal_nome"] or e["chat"] for e in no_ar] if no_ar
            else [nomes.get(c, f"canal {c}") for c in (p["canais"] or [])],
            "no_ar": len(no_ar),
            "convite": bool((p["dados"] or {}).get("convites")), "entraram": entradas.get(p["id"], 0),
            **_tipo_lista(p),
        })
        if len(saida) >= 40:
            break
    return saida


def _tipo_lista(p):
    """Artigo e enquete vão com o conteúdo original, para o painel reaproveitar sem estragar."""
    tipo = postador.tipo_post(p)
    if tipo == "artigo":
        return {"tipo": tipo, "html": p["legenda"], "capa": (p["dados"] or {}).get("capa", "")}
    if tipo == "enquete":
        return {"tipo": tipo, "enquete": p["dados"]["enquete"]}
    return {"tipo": tipo}


def anuncios_antigos(ja=()):
    """Anúncios que você escreveu e que já saíram do ar: dá para usar de novo."""
    saida, vistos = [], set()
    entradas = _entradas()
    for p in banco.posts(limite=300):
        if p["origem"] != "manual" or p["id"] in ja or p["status"] in ("agendado", "rascunho"):
            continue
        texto = para_editor(p["legenda"])
        chave = (texto or "").strip()[:200]
        if not chave or chave in vistos:
            continue
        vistos.add(chave)
        botao = (p["botoes"] or [[{}]])[0][0] if p["botoes"] else {}
        saida.append({"id": p["id"], "titulo": p["titulo"], "status": p["status"], "texto": texto,
                      "botao_texto": botao.get("text", ""), "botao_url": botao.get("url", ""), "botao_cor": botao.get("style", ""),
                      "foto": p["foto"] if str(p["foto"] or "").startswith("http") else "",
                      "quando": p.get("agendado_para") or p.get("criado"),
                      "convite": bool((p["dados"] or {}).get("convites")), "entraram": entradas.get(p["id"], 0),
                      **_tipo_lista(p)})
        if len(saida) >= 20:
            break
    return saida


def canais_com_tipo():
    """Canais da tabela; os de conteúdo com IA levam "conteudo" (o nicho), para o painel não mostrar duas vezes."""
    try:
        import central
        mapa = {k.lower(): v for k, v in central.canais_conteudo().items()}
    except Exception:
        mapa = {}
    lista = banco.canais()
    for c in lista:
        c["conteudo"] = mapa.get(str(c["chat"]).lower(), "")
    return lista


def baixar_fotos_depois():
    """Na nuvem, pede ao GitHub para baixar de novo as fotos dos canais (workflow fotos.yml, ~1 minuto)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return
    try:
        import requests
        requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/fotos.yml/dispatches",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"ref": "main"}, timeout=20)
    except Exception as x:
        print(f"[fotos] não pedi a foto: {x}")


@app.get("/api/resumo")
def resumo():
    e = postador.estado()
    return {
        "agora": banco.agora(),
        "proxima": postador.proxima_hora(),
        "postados": banco.sql("SELECT COUNT(*) n FROM posts WHERE status='postado'", um=True)["n"],
        "canais": canais_com_tipo(),
        "agendados": banco.posts(status=("agendado",)),
        "fila": banco.posts(status=("fila",), limite=200),
        "revisar": banco.posts(status=("revisar",)),
        "historico": [p for p in banco.posts(limite=60) if p["status"] not in ("fila", "agendado", "revisar")],
        "no_ar": banco.envios_no_ar(),
        "lotes": (_l := lotes()),
        "anuncios_antigos": anuncios_antigos({x["id"] for x in _l}),
        "desempenho": metricas.resumo(),
        "ajustes": {
            "pausado": bool(e.get("pausado")),
            "pausa_total": bool(e.get("pausa_total")),
            "ia_gratis": bool(e.get("ia_gratis")),
            "ia_auto": bool(e.get("ia_auto", True)),
            "aprovacao": bool(postador.opcao("aprovacao")),
            "horarios": postador.opcao("horarios"),
            "expira_auto_horas": postador.opcao("expira_auto_horas"),
            "garimpando": postador._garimpando.is_set(),
            "admin": bool(e.get("admin")),
            "painel_url": e.get("painel_url"),
        },
    }


# ---------- posts ----------
def formatar(texto):
    """Texto simples -> HTML do Telegram. **negrito**, __itálico__, ~~riscado~~, [texto](link)."""
    t = html.escape(texto.strip(), quote=False)
    links = []

    def guardar(m):  # tira o endereço do caminho para o __ e o ** não mexerem nele
        links.append(m.group(2).replace('"', "%22"))
        return f"\x00{len(links) - 1}\x01{m.group(1)}\x02"
    t = re.sub(r"\[([^\]\n]+)\]\(((?:https?|tg)://[^\s)]+)\)", guardar, t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"__(.+?)__", r"<i>\1</i>", t, flags=re.S)
    t = re.sub(r"~~(.+?)~~", r"<s>\1</s>", t, flags=re.S)
    return postador.html_valido(re.sub(r"\x00(\d+)\x01(.*?)\x02", lambda m: f'<a href="{links[int(m.group(1))]}">{m.group(2)}</a>', t, flags=re.S))


def visivel(legenda):
    """Quantos caracteres o Telegram conta (sem as marcações)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", legenda)))


def para_editor(h):
    """HTML do Telegram -> o texto do editor do painel."""
    t = re.sub(r'<a href="([^"]+)">(.*?)</a>', lambda m: f"[{m.group(2)}]({html.unescape(m.group(1))})", h, flags=re.S)
    t = re.sub(r"</?b>", "**", t)
    t = re.sub(r"</?i>", "__", t)
    t = re.sub(r"</?s>", "~~", t)
    return html.unescape(re.sub(r"<[^>]+>", "", t))


@app.get("/api/crescimento")
def crescimento(dias: int = 30):
    return metricas.crescimento(max(1, min(dias, 365)))


EXT_MIDIA = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov", ".webm", ".m4v")

# Tags da mensagem rica do Telegram (Bot API 10.1, "Rich HTML style"). Qualquer outra é recusada.
TAGS_ARTIGO = set("""a b strong i em u ins s strike del code mark sub sup tg-spoiler tg-reference tg-emoji tg-time
tg-math br h1 h2 h3 h4 h5 h6 p pre footer hr ul ol li input blockquote cite aside img video audio tg-document
figure figcaption tg-map tg-collage tg-slideshow table caption tr th td details summary tg-math-block
tg-button tg-button-row""".split())


def artigo_html(h):
    """Confere o HTML do artigo antes de guardar: só as tags do Telegram, nada de script nem evento."""
    h = (h or "").strip()
    if not re.sub(r"<[^>]+>|\s|&nbsp;", "", h) and not re.search(r"<(img|video|audio|tg-document|tg-map|table|hr)\b", h):
        erro("Escreva o artigo.")
    for tag in re.findall(r"</?([a-zA-Z][\w-]*)", h):
        if tag.lower() not in TAGS_ARTIGO:
            erro(f"O artigo tem um elemento que o Telegram não aceita: <{tag}>.")
    if re.search(r"\son\w+\s*=|javascript:", h, re.I):
        erro("O artigo tem um código que não é permitido.")
    n = len(html.unescape(re.sub(r"<[^>]+>", "", h)))
    if n > 32768:
        erro(f"Artigo grande demais: {n} caracteres. O Telegram aceita 32.768.")
    if len(re.findall(r"<(img|video|audio|tg-document)\b", h)) > 49:
        erro("O artigo pode ter no máximo 50 imagens, vídeos, áudios e arquivos.")
    if len(re.findall(r"<(p|h[1-6]|pre|footer|hr|li|blockquote|aside|img|video|audio|tg-document|tg-map|tr|details|tg-math-block|tg-button-row)\b", h)) > 500:
        erro("O artigo passou de 500 blocos (parágrafos, itens de lista, linhas de tabela...). Divida em dois.")
    return h


def enquete_valida(texto):
    """Confere a enquete e devolve os campos do sendPoll."""
    try:
        e = json.loads(texto or "{}")
    except ValueError:
        erro("Enquete com formato errado.")
    pergunta = str(e.get("pergunta", "")).strip()
    if not 1 <= len(pergunta) <= 300:
        erro("A pergunta precisa ter de 1 a 300 letras.")
    opcoes = [str(o).strip() for o in e.get("opcoes") or [] if str(o).strip()]
    if not 1 <= len(opcoes) <= 12:
        erro("A enquete precisa ter de 1 a 12 opções.")
    if any(len(o) > 100 for o in opcoes):
        erro("Cada opção pode ter no máximo 100 letras.")
    poll = {"question": pergunta, "options": [{"text": o} for o in opcoes],
            "is_anonymous": True, "allows_multiple_answers": bool(e.get("multipla"))}  # canal só aceita voto anônimo
    if e.get("quiz"):
        certas = sorted({int(i) for i in e.get("certas") or [] if 0 <= int(i) < len(opcoes)})
        if not certas:
            erro("No modo quiz, marque a resposta certa.")
        if len(certas) > 1 and not poll["allows_multiple_answers"]:
            erro("Mais de uma resposta certa só com múltipla escolha ligada.")
        poll.update(type="quiz", correct_option_ids=certas)
        explicacao = str(e.get("explicacao", "")).strip()
        if len(explicacao) > 200:
            erro("A explicação do quiz pode ter no máximo 200 letras.")
        if explicacao:
            poll["explanation"] = explicacao
    return poll


@app.post("/api/posts")
async def criar_post(
    texto: str = Form(""), foto_url: str = Form(""), foto: UploadFile | None = File(None),
    botao_texto: str = Form(""), botao_url: str = Form(""), botao_cor: str = Form(""), canais: str = Form(""),
    modo: str = Form("agora"), quando: str = Form(""), expira_horas: str = Form(""),
    saida: str = Form(""), fixar: str = Form(""), tipo: str = Form("post"), enquete: str = Form(""), formato: str = Form("leitura"),
):
    extra_tipo = {}
    if tipo == "enquete":
        extra_tipo = {"tipo": "enquete", "enquete": enquete_valida(enquete)}
        legenda = html.escape(extra_tipo["enquete"]["question"], quote=False)
    elif tipo == "artigo":
        legenda = artigo_html(texto)
        extra_tipo = {"tipo": "artigo", "formato": "chat" if formato == "chat" else "leitura"}
    else:
        legenda = formatar(texto)
        if not legenda:
            erro("Escreva o texto do post.")
    caminho = ""
    if foto and foto.filename and tipo != "enquete":
        ext = Path(foto.filename).suffix.lower()
        if ext not in EXT_MIDIA:
            erro("Use foto (JPG, PNG, WEBP), GIF ou vídeo MP4.")
        caminho = f"uploads/{uuid.uuid4().hex}{ext}"
        (PASTA / caminho).write_bytes(await foto.read())
    elif foto_url.strip() and tipo != "enquete":
        caminho = foto_url.strip()
    if tipo == "artigo" and caminho:  # no artigo a foto vira a capa, no topo
        extra_tipo["capa"], caminho = caminho, ""
    limite = 1024 if caminho else 4096
    if tipo == "post" and visivel(legenda) > limite:
        erro(f"Texto grande demais: {visivel(legenda)} caracteres. "
             + ("Com foto ou vídeo, o Telegram aceita 1024." if caminho else "O Telegram aceita 4096."))
    botoes = []
    if botao_texto.strip() and botao_url.strip():
        if not botao_url.startswith(("http://", "https://", "tg://")):
            erro("O link do botão precisa começar com https://")
        botoes = [[{"text": botao_texto.strip(), "url": botao_url.strip()}]]
        if botao_cor in banco.CORES_BOTAO:
            botoes[0][0]["style"] = botao_cor
    ids = [int(c) for c in canais.split(",") if c.strip()]
    if not ids:
        erro("Escolha pelo menos um canal.")
    horas = float(expira_horas.replace(",", ".")) if expira_horas.strip() else None

    agendado = None
    status = "agendado"
    if modo == "agendar":
        if not quando:
            erro("Escolha o dia e a hora.")
        agendado = quando.replace("T", " ")[:16]
        if agendado <= banco.agora():
            erro("Essa hora já passou.")
    elif modo == "fila":
        status = "fila"
    else:
        agendado = banco.agora()
    saida_em = saida.replace("T", " ")[:16] if saida.strip() else None
    if saida_em and saida_em <= (agendado or banco.agora()):
        erro("A hora de sair do ar precisa ser depois da hora de entrar.")
    extra = {k: v for k, v in (("saida_em", saida_em), ("fixar", fixar in ("1", "true", "on"))) if v}
    extra.update(extra_tipo)
    if tipo == "artigo":
        linhas = [x.strip() for x in html.unescape(re.sub(r"</(p|h[1-6]|li|pre|blockquote|aside|footer)>|<br>", "\n",
                                                          legenda)).split("\n")]
        titulo = next((re.sub(r"<[^>]+>", "", x).strip() for x in linhas if re.sub(r"<[^>]+>", "", x).strip()), "Artigo")[:80]
    else:
        titulo = ("📊 " if tipo == "enquete" else "") + re.sub(r"<[^>]+>", "", legenda).split("\n")[0][:80]
    pid = banco.novo_post("manual", legenda, foto=caminho, botoes=botoes, canais_ids=ids,
                          agendado_para=agendado, expira_horas=horas, status=status, titulo=titulo, dados=extra)
    if modo == "agora":
        n = postador.publicar_seguro(pid, conferir=False)
        p = banco.post(pid)
        if not n:
            erro(f"Não consegui postar. {p.get('erro') or ''}")
        aviso = f" Atenção: {p['erro']}" if p.get("erro") else ""
        return {"ok": True, "msg": f"Postado em {n} canal(is).{aviso}"}
    pausa = " Tudo está pausado: ele sai quando você religar." if postador.pausa_total() else ""
    return {"ok": True, "msg": ("Agendado." if modo == "agendar" else "Entrou na fila automática.") + pausa}


# ---------- criar conteúdo ----------
@app.post("/api/criar/amazon")
def criar_amazon(dados: dict = Body(...)):
    """Link da Amazon (livro ou qualquer produto) -> post pronto, com a tag de afiliado."""
    import escritor
    import garimpeiro
    try:
        item = garimpeiro.ler_produto(str(dados.get("link", "")))
    except (ValueError, RuntimeError) as x:
        erro(str(x))
    except Exception as x:
        erro(f"Não consegui abrir a página da Amazon ({type(x).__name__}). Tente de novo em 1 minuto.")
    if dados.get("ia"):
        escritor.escrever([item])
    else:
        item["texto_post"] = escritor._resumo_simples(item.get("descricao") or item.get("sobre") or "")
        item["tags"] = []
    botao = escritor.botao(item)[0]
    return {"ok": True, "tipo": item["tipo"], "texto": para_editor(escritor.legenda(item)),
            "foto": item.get("capa", ""), "botao_texto": botao["text"], "botao_url": botao["url"],
            "msg": "Post montado. Confira e ajuste o que quiser."}


@app.post("/api/criar/ia")
def criar_ia(dados: dict = Body(...)):
    import escritor
    tema = str(dados.get("tema", "")).strip()
    if len(tema) < 5:
        erro("Conte em uma frase sobre o que é o post.")
    texto = escritor.post_livre(tema, str(dados.get("formato", "dica")), str(dados.get("nicho", "")))
    if not texto:
        erro("A IA não respondeu agora. Tente de novo em 1 minuto.")
    return {"ok": True, "texto": texto, "msg": "Texto pronto. Revise antes de postar."}


@app.post("/api/posts/{pid}/cancelar")
def cancelar(pid: int):
    banco.mudar_post(pid, status="cancelado")
    return {"ok": True, "msg": "Cancelado."}


@app.post("/api/posts/{pid}/aprovar")
def aprovar(pid: int):
    p = banco.post(pid) or erro("Post não existe.", 404)
    if p["status"] != "revisar":
        return {"ok": True, "msg": "Esse livro não está esperando aprovação."}
    d = p.get("dados") or {}
    d["aprovado"] = True
    banco.mudar_post(pid, status="fila", dados=d)
    return {"ok": True, "msg": "Aprovado: entrou na fila."}


@app.post("/api/posts/{pid}/agora")
def postar_agora(pid: int):
    p = banco.post(pid) or erro("Post não existe.", 404)
    if p["status"] in ("postado", "publicando"):
        return {"ok": True, "msg": "Esse post já foi para o canal."}
    # você mandou postar: vai mesmo que a promoção tenha acabado (o link continua com a tag)
    n = postador.publicar_seguro(pid, conferir=p["origem"] != "manual", forcar=True)
    if not n:
        p = banco.post(pid)
        erro("Não foi: " + (p.get("erro") or "nenhum canal recebeu."))
    return {"ok": True, "msg": f"Postado em {n} canal(is)."}


# ---------- um post em vários canais: editar, fixar, apagar tudo ----------
def _canal_do_envio(e):
    return banco.sql("SELECT * FROM canais WHERE id=?", (e["canal_id"],), um=True) or {"chat": e["chat"], "nome": e["chat"]}


@app.post("/api/posts/{pid}/editar")
def editar_post(pid: int, dados: dict = Body(...)):
    p = banco.post(pid) or erro("Post não existe.", 404)
    mudar = {}
    tipo = postador.tipo_post(p)
    if tipo != "post":  # a lista manda todos os campos: só reclama do que mudou de verdade
        bt = p["botoes"][0][0] if p["botoes"] and p["botoes"][0] else {}
        mudou_texto = "texto" in dados and str(dados["texto"]) != para_editor(p["legenda"])
        mudou_botao = tipo == "enquete" and any(
            k in dados and str(dados[k] or "") != str(bt.get(c, "")) for k, c in
            (("botao_texto", "text"), ("botao_url", "url"), ("botao_cor", "style")))
        if mudou_texto or mudou_botao:
            erro(f"{'A enquete' if tipo == 'enquete' else 'O texto do artigo'} não muda depois de criado. Apague e crie de novo.")
        for k in ("texto",) + (("botao_texto", "botao_url", "botao_cor") if tipo == "enquete" else ()):
            dados.pop(k, None)
    if "texto" in dados:
        legenda = formatar(str(dados["texto"]))
        if not legenda:
            erro("Escreva o texto do post.")
        limite = 1024 if p["foto"] else 4096
        if visivel(legenda) > limite:
            erro(f"Texto grande demais: {visivel(legenda)} caracteres. O Telegram aceita {limite}.")
        mudar["legenda"] = p["legenda"] = legenda
        mudar["titulo"] = re.sub(r"<[^>]+>", "", legenda).split("\n")[0][:80]
    if "botao_texto" in dados or "botao_url" in dados:
        bt, bu = str(dados.get("botao_texto", "")).strip(), str(dados.get("botao_url", "")).strip()
        if bt and bu and not bu.startswith(("http://", "https://", "tg://")):
            erro("O link do botão precisa começar com https://")
        bc = str(dados.get("botao_cor", ""))
        mudar["botoes"] = p["botoes"] = [[{"text": bt, "url": bu, **({"style": bc} if bc in banco.CORES_BOTAO else {})}]] \
            if bt and bu else []
    if dados.get("quando") and p["status"] == "agendado":
        q = str(dados["quando"]).replace("T", " ")[:16]
        if q <= banco.agora():
            erro("Essa hora de entrar já passou.")
        mudar["agendado_para"] = q
    if "saida" in dados:
        s = str(dados["saida"] or "").replace("T", " ")[:16] or None
        if s and s <= max(banco.agora(), mudar.get("agendado_para") or p["agendado_para"] or ""):
            erro("A hora de sair do ar precisa ser depois da hora de entrar.")
        p["dados"]["saida_em"] = s
        if not s:
            p["dados"].pop("saida_em", None)
        mudar["dados"] = p["dados"]
        banco.sql("UPDATE envios SET expira_em=? WHERE post_id=? AND status='no_ar'", (s, pid))
    if mudar:
        banco.mudar_post(pid, **mudar)
    feitos, erros = 0, []
    if "legenda" in mudar or "botoes" in mudar:
        for e in banco.envios_do_post(pid):
            try:
                postador.editar_envio(e, p, _canal_do_envio(e))
                feitos += 1
            except RuntimeError as x:
                erros.append(f"{e['canal_nome'] or e['chat']}: {x}")
            time.sleep(0.1)
    msg = f"Salvo. Mudei o post em {feitos} canal(is)." if feitos else "Salvo."
    if erros:
        msg += " Não deu em: " + "; ".join(erros[:5])
    return {"ok": True, "msg": msg}


@app.post("/api/posts/{pid}/fixar")
def fixar_post(pid: int, dados: dict = Body(...)):
    p = banco.post(pid) or erro("Post não existe.", 404)
    sim = bool(dados.get("fixar", True))
    p["dados"]["fixar"] = sim
    banco.mudar_post(pid, dados=p["dados"])
    feitos, erros = 0, []
    envios = banco.envios_do_post(pid)
    ultimos = {}
    if sim and envios:  # a última mensagem que se conhece em cada canal: o aviso vem logo depois dela
        for r in banco.sql("SELECT chat, MAX(CAST(message_id AS INTEGER)) AS m FROM envios GROUP BY chat"):
            ultimos[r["chat"]] = r["m"]

    def _um(e):
        postador.fixar(e["chat"], e["message_id"], sim)
        if sim:
            try:
                postador.apagar_aviso_fixado(e["chat"], e["message_id"], ultimos.get(e["chat"]), tentativas=8)
            except Exception as x:
                print("[aviso fixado]", x)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as grupo:
        futuros = [(e, grupo.submit(_um, e)) for e in envios]
        for e, fut in futuros:
            try:
                fut.result()
                banco.sql("UPDATE envios SET fixado=? WHERE id=?", (int(sim), e["id"]))
                feitos += 1
            except RuntimeError as x:
                erros.append(f"{e['canal_nome'] or e['chat']}: {x}")
    if p["status"] == "agendado" and not feitos:
        return {"ok": True, "msg": "Vai entrar fixado." if sim else "Vai entrar sem fixar."}
    msg = f"{'Fixado' if sim else 'Desafixado'} em {feitos} canal(is)."
    if erros:
        msg += " Não deu em: " + "; ".join(erros[:5]) + " (o robô precisa da permissão de fixar mensagens)."
    return {"ok": True, "msg": msg}


def _apagar_envios(envios):
    feitos, erros = 0, []
    for e in envios:
        try:
            postador.apagar(e["chat"], e["message_id"])
        except RuntimeError as x:
            if "not found" not in str(x):
                erros.append(f"{e.get('canal_nome') or e['chat']}: {x}")
                continue
        banco.marcar_envio(e["id"], "apagado")
        feitos += 1
        time.sleep(0.05)
    return feitos, erros


@app.post("/api/posts/{pid}/apagar")
def apagar_post(pid: int):
    p = banco.post(pid) or erro("Post não existe.", 404)
    if p["status"] in ("agendado", "fila"):
        banco.mudar_post(pid, status="cancelado")
    feitos, erros = _apagar_envios(banco.envios_do_post(pid))
    msg = f"Apagado de {feitos} canal(is)." if feitos else "Cancelado. Ele não vai entrar."
    if erros:
        msg += " Não deu em: " + "; ".join(erros[:5])
    return {"ok": True, "msg": msg}


@app.post("/api/envios/apagar-tudo")
def apagar_tudo(dados: dict = Body(default={})):
    """Tira do ar TODOS os posts do robô, em todos os canais. Com agendados=true, cancela também os agendados."""
    feitos, erros = _apagar_envios(banco.envios_no_ar(limite=2000))
    cancelados = 0
    if dados.get("agendados"):
        for p in banco.posts(status=("agendado",)):
            banco.mudar_post(p["id"], status="cancelado")
            cancelados += 1
    msg = f"Apaguei {feitos} post(s) dos canais."
    if cancelados:
        msg += f" Cancelei {cancelados} agendado(s)."
    if erros:
        msg += f" {len(erros)} não deram: " + "; ".join(erros[:3])
    return {"ok": True, "msg": msg}


# ---------- apagar ----------
@app.post("/api/envios/{eid}/apagar")
def apagar_envio(eid: int):
    e = banco.sql("SELECT * FROM envios WHERE id=?", (eid,), um=True) or erro("Envio não existe.", 404)
    try:
        postador.apagar(e["chat"], e["message_id"])
    except RuntimeError as x:
        if "not found" not in str(x):
            erro(f"O Telegram não deixou apagar: {x}")
    banco.marcar_envio(eid, "apagado")
    return {"ok": True, "msg": "Apagado do canal."}


@app.post("/api/apagar-link")
async def apagar_link(request: Request):
    link = (await request.json()).get("link", "")
    try:
        chat, mid = postador.ler_link(link)
        postador.apagar(chat, mid)
    except (ValueError, RuntimeError) as x:
        erro(str(x))
    banco.sql("UPDATE envios SET status='apagado', apagado_em=? WHERE message_id=? AND status='no_ar'",
              (banco.agora(), mid))
    return {"ok": True, "msg": "Mensagem apagada."}


# ---------- canais ----------
@app.post("/api/canais")
async def adicionar_canal(request: Request):
    bruto = (await request.json()).get("chat", "").strip()
    m = re.search(r"t\.me/([A-Za-z0-9_]{4,})", bruto)
    chat = "@" + m.group(1) if m else bruto
    if not chat.startswith(("@", "-100")):
        chat = "@" + chat.lstrip("@")
    try:
        info = postador.tg("getChat", chat_id=chat)
        eu = postador.tg("getMe")
        membro = postador.tg("getChatMember", chat_id=info["id"], user_id=eu["id"])
    except RuntimeError as x:
        erro(f"Não achei o canal ou o robô não está nele. Ponha @{os.environ.get('BOT_NOME', 'o robô')} "
             f"como administrador primeiro. ({x})")
    if membro["status"] != "administrator" or not membro.get("can_post_messages", True):
        erro("O robô está no canal, mas não é administrador com permissão de postar.")
    chat_final = f"@{info['username']}" if info.get("username") else str(info["id"])
    ja = banco.mesmo_canal(chat_final, str(info["id"]))
    banco.novo_canal(chat_final, info.get("title", chat_final), auto=False, tg_id=str(info["id"]))
    baixar_fotos_depois()
    aviso = "" if membro.get("can_delete_messages") else \
        " Atenção: sem a permissão 'Apagar mensagens', o robô não consegue apagar posts nem fazer a validade."
    if ja:  # mesmo canal com outro @: não duplica, só atualiza
        return {"ok": True, "chat": chat_final, "msg": f"Esse canal já estava aqui. Atualizei o @ para {chat_final} "
                "e mantive tudo dele (espelhos, horários e histórico)." + aviso}
    return {"ok": True, "chat": chat_final, "msg": f"Canal {info.get('title')} adicionado. A foto dele aparece em 1 ou 2 minutos." + aviso}


@app.post("/api/canais/{cid}")
async def mudar_canal(cid: int, request: Request):
    dados = await request.json()
    if "auto" in dados:
        dados["auto"] = int(bool(dados["auto"]))
    if "assinatura" in dados:
        a = str(dados["assinatura"]).strip()
        dados["assinatura"] = a if not a or a.startswith("@") else "@" + a
    if "horarios" in dados:  # vazio = segue os horários gerais
        dados["horarios"] = " ".join(sorted(set(re.findall(r"\b\d{2}:\d{2}\b", str(dados["horarios"])))))
    if "cor_botao" in dados and dados["cor_botao"] not in banco.CORES_BOTAO:
        dados["cor_botao"] = ""
    if "recebe" in dados:
        dados["recebe"] = ",".join(t for t in ("livro", "oferta") if t in str(dados["recebe"]))
    if "espelho_de" in dados:  # vazio = canal normal; um id = repete tudo que sai naquele canal
        pai_id = int(dados["espelho_de"]) if str(dados["espelho_de"] or "").strip().isdigit() else None
        if pai_id is not None:
            pai = banco.sql("SELECT * FROM canais WHERE id=? AND ativo=1", (pai_id,), um=True)
            if pai_id == cid:
                erro("Um canal não pode ser espelho dele mesmo.")
            if not pai:
                erro("Não achei o canal principal escolhido.")
            if pai.get("espelho_de") and pai["espelho_de"] != cid:
                erro(f"{pai['nome'] or pai['chat']} já é espelho de outro canal. Escolha o canal principal.")
        dados["espelho_de"] = pai_id

    novo_chat = str(dados.pop("chat", "") or "").strip()
    msg = "Canal atualizado."
    if novo_chat:
        msg = trocar_arroba(cid, novo_chat) or msg
    if dados.get("assinatura"):  # assinatura igual ao @ do canal (de hoje ou antigo) = vazia: segue o @ de hoje
        c = banco.sql("SELECT chat, antigos FROM canais WHERE id=?", (cid,), um=True) or {}
        proprios = {x.lower().lstrip("@") for x in [c.get("chat") or "", *(c.get("antigos") or "").split(",")] if x}
        if dados["assinatura"].lower().lstrip("@") in proprios:
            dados["assinatura"] = ""
    if dados.get("espelho_de"):  # o escolhido vira o principal; quem copiava este passa a copiar ele
        banco.sql("UPDATE canais SET espelho_de=NULL WHERE id=?", (dados["espelho_de"],))
        banco.sql("UPDATE canais SET espelho_de=? WHERE espelho_de=? AND id<>?", (dados["espelho_de"], cid, dados["espelho_de"]))
    banco.mudar_canal(cid, **{k: v for k, v in dados.items() if k != "remover"})
    if dados.get("remover"):
        banco.sql("UPDATE canais SET ativo=0 WHERE id=?", (cid,))
        banco.sql("UPDATE canais SET espelho_de=NULL WHERE espelho_de=?", (cid,))  # espelhos dele viram normais
    return {"ok": True, "msg": msg}


def trocar_arroba(cid, bruto):
    """Você trocou o @ do canal no Telegram: muda só o endereço aqui. Posts, espelhos, horários e
    histórico continuam. Se o @ novo tinha virado um canal repetido, junta os dois."""
    c = banco.sql("SELECT * FROM canais WHERE id=?", (cid,), um=True)
    if not c:
        erro("Não achei esse canal.")
    m = re.search(r"t\.me/([A-Za-z0-9_]{4,})", bruto)
    chat = "@" + m.group(1) if m else bruto
    if not chat.startswith(("@", "-100")):
        chat = "@" + chat.lstrip("@")
    if chat.lower() == c["chat"].lower():
        return None
    try:
        info = postador.tg("getChat", chat_id=chat)
        eu = postador.tg("getMe")
        membro = postador.tg("getChatMember", chat_id=info["id"], user_id=eu["id"])
    except RuntimeError as x:
        erro(f"Não achei o canal {chat} ou o robô não está nele. ({x})")
    if c.get("tg_id") and str(info["id"]) != str(c["tg_id"]):
        erro(f"{chat} é outro canal, não este. Confira o @ novo no Telegram.")
    if membro["status"] not in ("administrator", "creator"):
        erro("O robô não é administrador desse canal.")
    novo = f"@{info['username']}" if info.get("username") else str(info["id"])
    banco.trocar_chat(cid, novo, str(info["id"]))
    baixar_fotos_depois()
    return f"Pronto: o canal agora é {novo}. Continua postando e espelhando igual."


# ---------- ajustes ----------
@app.post("/api/ajustes")
async def ajustes(request: Request):
    d = await request.json()
    campos = {}
    if "pausado" in d:
        campos["pausado"] = bool(d["pausado"])
    if "aprovacao" in d:
        campos["aprovacao"] = bool(d["aprovacao"])
    for k in ("ia_gratis", "ia_auto"):
        if k in d:
            campos[k] = bool(d[k])
    if "horarios" in d:
        hs = sorted(set(h for h in re.findall(r"\b\d{2}:\d{2}\b", d["horarios"])))
        campos["horarios"] = hs
    if "expira_auto_horas" in d:
        v = str(d["expira_auto_horas"]).strip().replace(",", ".")
        campos["expira_auto_horas"] = float(v) if v else None
    msg = "Ajustes salvos."
    if "pausa_total" in d:
        antes = postador.pausa_total()
        campos["pausa_total"] = bool(d["pausa_total"])
        if campos["pausa_total"]:
            msg = "Tudo pausado. Nada sai até você religar (as saídas do ar continuam)."
    postador.mudar_estado(**campos)
    if "pausa_total" in d and antes and not campos["pausa_total"]:
        n = postador.soltar_agendados()
        msg = f"Tudo religado. {n} agendado(s) que passaram da hora entraram agora." if n else "Tudo religado."
    return {"ok": True, "msg": msg}


# ---------- canal de inglês (quem posta é a nuvem; o painel mostra a fila e manda prévias) ----------
ESPELHO = PASTA / "nuvem-espelho.git"
_ingles_cache = {"hora": 0, "estado": None, "fonte": ""}


def estado_ingles_nuvem():
    """O estado.json do inglês que está no GitHub (a nuvem é quem posta). Guarda por 2 minutos."""
    import ingles
    if time.time() - _ingles_cache["hora"] < 120 and _ingles_cache["estado"] is not None:
        return _ingles_cache["estado"], _ingles_cache["fonte"]
    estado, fonte = ingles.estado(), "pc"
    if ESPELHO.exists():
        try:
            git = ["git", f"--git-dir={ESPELHO}"]
            subprocess.run(git + ["fetch", "-q", "origin", "main"], timeout=40, check=True,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, capture_output=True)
            texto = subprocess.run(git + ["show", "FETCH_HEAD:ingles/estado.json"], timeout=20, check=True,
                                   capture_output=True, encoding="utf-8").stdout
            estado, fonte = json.loads(texto), "nuvem"
        except Exception as e:
            print(f"[inglês] não li o estado da nuvem: {e}")
    _ingles_cache.update(hora=time.time(), estado=estado, fonte=fonte)
    return estado, fonte


@app.get("/api/ingles")
def ingles_resumo():
    import ingles
    estado, fonte = estado_ingles_nuvem()
    feitos = set(estado.get("postados", []))
    itens = ingles.banco()
    fila = [{"id": i["id"], "tipo": i["tipo"], "titulo": i.get("titulo") or i.get("quiz", {}).get("pergunta", ""),
             "imagem": Path((i.get("imagens") or [""])[0]).name, "slides": len(i.get("imagens", []))}
            for i in itens if i["id"] not in feitos]
    return {"canal": ingles.canal(), "horarios": ingles.CFG.get("horarios", []), "fonte": fonte,
            "postados": len(feitos), "ultimo": estado.get("ultimo"), "fila": fila,
            "dias": round(len(fila) / max(len(ingles.CFG.get("horarios", [])) or 3, 1), 1),
            "acoes": "https://github.com/manoelmigueis/robo-telegram/actions/workflows/ingles.yml"}


@app.get("/api/ingles/img/{nome}")
def ingles_img(nome: str):
    import ingles
    arquivo = (ingles.PASTA / "img" / nome).resolve()
    if arquivo.parent != (ingles.PASTA / "img").resolve() or not arquivo.exists():
        erro("Imagem não encontrada.", 404)
    return FileResponse(arquivo, headers={"Cache-Control": "max-age=86400"})


@app.post("/api/ingles/previa")
def ingles_previa(dados: dict = Body(default={})):
    import ingles
    admin = postador.estado().get("admin")
    if not admin:
        erro("O robô ainda não sabe quem é o dono. Mande /start para ele no Telegram.")
    estado, _ = estado_ingles_nuvem()
    feitos = set(estado.get("postados", []))
    escolha = dados.get("id")
    itens = [i for i in ingles.banco() if i["id"] not in feitos and (not escolha or i["id"] == escolha)][:1 if escolha else 3]
    if itens:
        postador.avisar("👀 Prévia do canal de inglês. Não precisa fazer nada: já está na agenda e sai sozinho no canal.")
    for i in itens:
        ingles.enviar(admin, i)
    return {"ok": True, "msg": f"Mandei {len(itens)} prévia(s) no seu privado do Telegram."}


# ---------- canal de cursos grátis da Udemy ----------
@app.get("/api/cursos")
def cursos_lista():
    """Busca no site (Couponami) os cursos grátis de hoje e ontem que ainda não saíram no canal."""
    import cursos
    achados = cursos.garimpar()
    e = cursos.estado()
    return {"canal": cursos.canal(), "cursos": achados[:40], "postados": len(e["postados"]), "ultimo": e.get("ultimo")}


@app.post("/api/cursos/postar")
def cursos_postar(dados: dict = Body(default={})):
    import cursos
    c = {k: str(dados.get(k, "")) for k in ("slug", "titulo", "pagina", "idioma")}
    if not re.fullmatch(r"[\w-]+", c["slug"]) or not c["pagina"].startswith(cursos.SITE):
        erro("Curso inválido.")
    if c["slug"] in cursos.estado()["postados"]:
        return {"ok": True, "msg": "Esse curso já tinha saído no canal."}
    feito = cursos.postar_escolhido(c)
    if not feito:
        erro("O cupom desse curso já acabou ou não foi achado. Escolha outro.")
    return {"ok": True, "msg": f"Postado no canal: {feito[0]}"}


# ---------- central dos canais de conteúdo (inglês e renda extra) ----------
def _central(funcao, *args):
    import central
    try:
        return funcao(*args)
    except central.Erro as x:
        erro(str(x))


@app.get("/api/central/{nicho}")
def central_resumo(nicho: str):
    import central
    return _central(central.resumo, nicho)


@app.get("/api/central/{nicho}/img/{nome}")
def central_img(nicho: str, nome: str):
    import central
    m = _central(central.modulo, nicho)
    arquivo = (m.PASTA / "img" / nome).resolve()
    if arquivo.parent != (m.PASTA / "img").resolve() or not arquivo.exists():
        erro("Imagem não encontrada.", 404)
    return FileResponse(arquivo, headers={"Cache-Control": "max-age=86400"})


@app.post("/api/central/{nicho}/{acao}")
def central_acao(nicho: str, acao: str, dados: dict = Body(default={})):
    import central
    pid = str(dados.get("id", ""))
    if acao == "postar":
        item, mid = _central(central.postar, nicho, pid or None)
        if not item:
            erro("A fila está vazia.")
        return {"ok": True, "msg": "Postado no canal." if mid else "Esse post já tinha saído no canal."}
    if acao == "tirar":
        _central(central.tirar, nicho, pid)
        return {"ok": True, "msg": "Tirado da fila."}
    if acao == "voltar":
        _central(central.voltar, nicho, pid)
        return {"ok": True, "msg": "Voltou para a fila."}
    if acao == "proximo":
        _central(central.proximo, nicho, pid)
        return {"ok": True, "msg": "Agora ele é o próximo a sair."}
    if acao == "agendar":
        iso = _central(central.agendar, nicho, pid, dados.get("quando", ""))
        return {"ok": True, "msg": "Agendado. Sai na primeira rodada depois da hora marcada (até 1 hora depois)."
                if iso else "Agendamento desfeito. Ele voltou para a fila."}
    if acao == "apagar":
        _central(central.apagar, nicho, pid)
        return {"ok": True, "msg": "Apagado do canal."}
    if acao == "previa":
        admin = postador.estado().get("admin")
        if not admin:
            erro("O robô ainda não sabe quem é o dono. Mande /start para ele no Telegram.")
        _central(central.previa, nicho, pid, admin)
        return {"ok": True, "msg": "Mandei a prévia no seu privado do Telegram, com os botões."}
    if acao == "criar":
        item = _central(central.criar, nicho, str(dados.get("tema", ""))[:300], str(dados.get("tipo", "lista")))
        return {"ok": True, "msg": f"Post novo criado e posto no fim da fila: {item.get('titulo', '')}", "item": item["id"]}
    if nicho == "prompts" and acao in ("aprovar", "descartar"):
        import prompts
        c = _central(prompts.aprovar if acao == "aprovar" else prompts.descartar, pid)
        return {"ok": True, "msg": f"Aprovado e posto no fim da fila: {c.get('titulo', '')}" if acao == "aprovar"
                else "Descartado."}
    if nicho == "prompts" and acao == "fonte_add":
        import prompts
        dom = _central(prompts.fonte_add, str(dados.get("url", "")))
        return {"ok": True, "msg": f"{dom} entrou na lista. O próximo garimpo já busca lá."}
    if nicho == "prompts" and acao == "fonte_tirar":
        import prompts
        _central(prompts.fonte_tirar, str(dados.get("url", "")))
        return {"ok": True, "msg": "Site tirado da lista."}
    if nicho == "prompts" and acao == "garimpar":
        return garimpar_prompts()
    if acao == "noticia":
        titulo = _central(central.postar_noticia, nicho)
        return {"ok": True, "msg": f"Notícia postada: {titulo[:120]}"}
    erro("Ação desconhecida.", 404)


def garimpar_prompts():
    import alvos
    try:
        alvos.garimpar_prompts()
    except RuntimeError as x:
        erro(str(x))
    return {"ok": True, "msg": "Garimpo de prompts começou. Em uns 5 minutos as prévias chegam no seu privado "
                               "e aparecem aqui em “Esperando aprovação”."}


@app.get("/api/alvos")
def alvos_lista():
    """Opções do ⛏ Garimpar e do 🚀 Postar agora, com o que ficou marcado da última vez."""
    import alvos
    e = postador.estado()
    return {"garimpar": alvos.GARIMPOS, "postar": alvos.opcoes_postar(),
            "marcados": {"g": e.get("escolha_g", []), "p": e.get("escolha_p", [])}}


@app.post("/api/alvos/{tipo}")
def alvos_fazer(tipo: str, dados: dict = Body(default={})):
    import alvos
    if tipo not in ("garimpar", "postar"):
        erro("Ação desconhecida.", 404)
    ops = alvos.GARIMPOS if tipo == "garimpar" else alvos.opcoes_postar()
    chaves = [k for k in dados.get("chaves", []) if k in ops]
    if not chaves:
        erro("Marque pelo menos um.")
    postador.mudar_estado(**{"escolha_" + tipo[0]: chaves})
    linhas = (alvos.garimpar if tipo == "garimpar" else alvos.postar)(chaves)
    return {"ok": True, "msg": " · ".join(linhas), "linhas": linhas}


@app.post("/api/garimpar")
def garimpar():
    ok = postador.garimpar_em_segundo_plano()
    return {"ok": True, "msg": "Garimpo começou. Leva uns 20 minutos." if ok else "Já está garimpando."}


def achar_cloudflared():
    for c in (shutil.which("cloudflared"), PASTA / "cloudflared.exe",
              Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links/cloudflared.exe",
              Path(os.environ.get("ProgramFiles(x86)", "")) / "cloudflared/cloudflared.exe",
              Path(os.environ.get("ProgramFiles", "")) / "cloudflared/cloudflared.exe"):
        if c and Path(c).is_file():
            return str(c)
    return None


def ligar_tunel(porta):
    """Abre um endereço https grátis (Cloudflare) para o painel e põe o botão no Telegram.
    O endereço muda cada vez que o robô liga; o botão é atualizado sozinho."""
    exe = achar_cloudflared()
    if not exe:
        print("[túnel] cloudflared não instalado: painel só no PC.")
        postador.mudar_estado(painel_url=None)
        return

    def trabalho():
        while True:
            proc = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{porta}"],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace",
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for linha in proc.stdout:
                m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", linha)
                if m:
                    url = m.group(0)
                    print(f"Painel na internet: {url}")
                    time.sleep(8)  # o endereço leva uns segundos para responder
                    postador.botao_do_painel(url)
                    postador.avisar(f"🌐 Painel no ar. Toque em “Painel”, ao lado de onde você digita, ou mande /painel.")
            proc.wait()
            print("[túnel] caiu, religando em 20 s")
            time.sleep(20)
    threading.Thread(target=trabalho, daemon=True).start()


def porta_livre(porta):
    import socket
    with socket.socket() as s:
        try:
            s.bind((os.environ.get("HOST", "127.0.0.1"), porta))
            return True
        except OSError:
            return False


def fechar_tuneis_velhos(porta):
    """Fecha túneis que sobraram de uma vez anterior (o cloudflared não morre junto com o robô)."""
    if os.name != "nt":
        subprocess.run(["pkill", "-f", f"cloudflared.*:{porta}"], check=False)
        return
    filtro = f"*127.0.0.1:{porta}*"
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='cloudflared.exe'\" | "
                    f"Where-Object {{ $_.CommandLine -like '{filtro}' }} | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                   check=False, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def ligar():
    porta = int(os.environ.get("PORTA", "8800"))
    if not porta_livre(porta):  # já tem um robô ligado: não liga outro (dois robôs brigam)
        print(f"O robô já está ligado (a porta {porta} está em uso). Não vou ligar outro.")
        raise SystemExit(3)
    fechar_tuneis_velhos(porta)
    postador.preparar_primeira_vez()
    threading.Thread(target=postador.rodar, daemon=True).start()
    # o painel da internet agora mora na nuvem (Vercel), aberto 24h; o do PC fica só no PC
    if os.environ.get("PAINEL_TUNEL") == "1":
        ligar_tunel(porta)
    print(f"Painel em http://localhost:{porta}  ({datetime.now():%d/%m %H:%M})")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=porta, log_level="warning")


if __name__ == "__main__":
    ligar()
