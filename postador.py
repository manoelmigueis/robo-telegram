"""Motor do robô: publica, agenda, apaga e garimpa. Quem liga tudo é o painel.py.

O que ele faz sozinho, o tempo todo:
  - posts "agendado" saem na data marcada, nos canais escolhidos;
  - envios com prazo de validade são apagados quando o prazo vence;
  - em cada horário de "horarios", posta o próximo livro/oferta da fila
    nos canais marcados como automáticos (antes confere na Amazon);
  - todo dia no "garimpo_diario", garimpa livros e ofertas e enche a fila.

Comandos no privado do robô: /menu /proximos /agora /aprovacao /garimpar /pausar /continuar /painel
(o /menu tem botões para tudo; com aprovação ligada, cada post chega antes como prévia)
"""
import json
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

import banco
import metricas
import escritor

PASTA = Path(__file__).parent
CONFIG = banco.CONFIG
ESTADO_ARQ = PASTA / "estado.json"
_trava = threading.RLock()
_garimpando = threading.Event()


# ---------- .env e estado ----------
def carregar_env():
    arq = PASTA / ".env"
    if arq.exists():
        for linha in arq.read_text(encoding="utf-8").splitlines():
            if "=" in linha and not linha.strip().startswith("#"):
                chave, valor = linha.split("=", 1)
                if valor.strip():
                    os.environ.setdefault(chave.strip(), valor.strip())


def estado():
    with _trava:
        return json.loads(ESTADO_ARQ.read_text(encoding="utf-8")) if ESTADO_ARQ.exists() else {}


def mudar_estado(**campos):
    with _trava:
        e = estado()
        e.update(campos)
        ESTADO_ARQ.write_text(json.dumps(e, ensure_ascii=False, indent=2), encoding="utf-8")
        return e


def opcao(chave):
    return estado().get(chave, CONFIG.get(chave))


# ---------- Telegram ----------
_troca = threading.local()  # (de, para): post de espelho, o @ do canal-pai vira o do espelho


class arroba_trocado:
    """Dentro do with, todo texto mandado ao Telegram sai com o @ (e o t.me/) do pai trocado pelo do espelho."""
    def __init__(self, de, para):
        self.par = (str(de or "").lstrip("@"), str(para or "").lstrip("@"))

    def __enter__(self):
        self.antes = getattr(_troca, "par", None)
        _troca.par = self.par if all(self.par) and not str(self.par[1]).lstrip("-").isdigit() else None
        return self

    def __exit__(self, *erro):
        _troca.par = self.antes


def _trocar_arroba(valor, de, para):
    if isinstance(valor, str):
        # link de uma mensagem (t.me/pai/123) fica: o número da mensagem é do canal-pai
        return re.sub(rf"(@|t\.me/){re.escape(de)}(?![A-Za-z0-9_])(?!/\d)", lambda m: m.group(1) + para, valor, flags=re.I)
    if isinstance(valor, dict):
        return {k: _trocar_arroba(v, de, para) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_trocar_arroba(v, de, para) for v in valor]
    return valor


def chat_certo(chat):
    """O canal trocou de @? Manda pelo id fixo dele (não muda nunca); sem id, pelo @ de hoje."""
    if not isinstance(chat, str) or not chat.startswith("@"):
        return chat
    try:
        c = banco.canal_por_chat(chat)
    except Exception:
        return chat
    if not c:
        return chat
    if str(c.get("tg_id") or "").lstrip("-").isdigit():
        return int(c["tg_id"])
    return c["chat"]


def chat_de_hoje(chat):
    """O @ de hoje de um canal (o config.json pode guardar um @ antigo)."""
    try:
        return banco.chat_atual(chat)
    except Exception:
        return chat


def espelhos_do_canal(principal, do_config=()):
    """@ de hoje dos espelhos de um canal: os do config.json mais os ligados no painel, sem repetir."""
    try:
        principal_hoje = banco.chat_atual(principal)
        lista = [banco.chat_atual(c) for c in do_config if c] + banco.espelhos_de(principal)
    except Exception:
        principal_hoje, lista = principal, [c for c in do_config if c]
    vistos, saida = {str(principal_hoje).lower(), str(principal).lower()}, []
    for c in lista:
        if str(c).lower() not in vistos:
            vistos.add(str(c).lower())
            saida.append(c)
    return saida


def nos_espelhos(principal, enviar, *args, do_config=()):
    """Repete um post nos espelhos do canal, trocando só o @. Espelho que falhar não derruba nada."""
    for chat in espelhos_do_canal(principal, do_config):
        try:
            with arroba_trocado(banco.chat_atual(principal), chat):
                enviar(chat, *args)
        except Exception as erro:
            print(f"[espelho] {chat} falhou: {erro}")


_TAG = re.compile(r"<(/?)(b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|blockquote)(\s[^>]*)?>", re.I)


def html_valido(t):
    """Conserta marcações cruzadas (<b><s>..</b>..</s>) que o Telegram recusa: fecha e reabre na ordem
    certa, joga fora o fechamento que sobra e fecha o que ficou aberto."""
    if not isinstance(t, str) or "<" not in t:
        return t
    out, pilha, pos = [], [], 0
    for m in _TAG.finditer(t):
        out.append(t[pos:m.start()])
        pos = m.end()
        nome = m.group(2).lower()
        if not m.group(1):
            pilha.append((nome, m.group(0)))
            out.append(m.group(0))
            continue
        if not any(n == nome for n, _ in pilha):
            continue  # fecha algo que não estava aberto
        reabrir = []
        while pilha[-1][0] != nome:
            n, abre = pilha.pop()
            out.append(f"</{n}>")
            reabrir.append((n, abre))
        pilha.pop()
        out.append(f"</{nome}>")
        for n, abre in reversed(reabrir):
            if n != "a":  # link não se reabre: o texto de fora fica sem link
                pilha.append((n, abre))
                out.append(abre)
    out.append(t[pos:])
    out += [f"</{n}>" for n, _ in reversed(pilha)]
    return re.sub(r"<(b|i|s|u)></\1>", "", "".join(out))


def tg(metodo, arquivos=None, **dados):
    if str(dados.get("parse_mode", "")).upper() == "HTML":
        for k in ("text", "caption"):
            if k in dados:
                dados[k] = html_valido(dados[k])
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{metodo}"
    if "chat_id" in dados and metodo != "getChat":  # getChat: pergunta ao Telegram quem é esse @ hoje
        dados["chat_id"] = chat_certo(dados["chat_id"])
    par = getattr(_troca, "par", None)
    if par and metodo.startswith(("send", "edit", "copy")):
        dados = {k: (_trocar_arroba(v, *par) if k in ("text", "caption", "reply_markup", "question") else v)
                 for k, v in dados.items()}
    if arquivos:
        dados = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in dados.items()}
        r = requests.post(url, data=dados, files=arquivos, timeout=70)
    else:
        r = requests.post(url, json=dados, timeout=70)
    resposta = r.json()
    if not resposta.get("ok"):
        raise RuntimeError(f"Telegram recusou {metodo}: {resposta.get('description')}")
    return resposta["result"]


def conferir_canais(forcar=False):
    """Uma vez por hora: guarda o id fixo de cada canal (ele não muda nunca) e, se você trocou
    o @ direto no Telegram, troca aqui também. Assim o canal segue postando e espelhando."""
    hora = banco.agora()[:13]
    if not forcar and estado().get("canais_conferidos") == hora:
        return
    mudar_estado(canais_conferidos=hora)
    eu = None
    for c in banco.canais():
        tem_id = str(c.get("tg_id") or "").lstrip("-").isdigit()
        try:
            info = tg("getChat", chat_id=int(c["tg_id"]) if tem_id else c["chat"])
            if not tem_id:  # sem o id ainda: só guarda se o robô é admin desse canal (não pega canal alheio)
                eu = eu or tg("getMe")
                if tg("getChatMember", chat_id=info["id"], user_id=eu["id"]).get("status") not in ("administrator", "creator"):
                    continue
        except Exception as x:
            print(f"[canais] não consegui conferir {c['chat']}: {x}")
            continue
        novo = f"@{info['username']}" if info.get("username") else str(info["id"])
        if str(info["id"]) != str(c.get("tg_id") or "") or novo.lower() != c["chat"].lower():
            if novo.lower() != c["chat"].lower():
                print(f"[canais] {c['chat']} agora é {novo}")
            banco.trocar_chat(c["id"], novo, str(info["id"]))


def avisar(texto):
    admin = estado().get("admin")
    if admin:
        try:
            tg("sendMessage", chat_id=admin, text=texto, disable_web_page_preview=True)
        except Exception as e:
            print(f"[aviso] {e}")


# vídeo e GIF: o file_id guardado leva "video:" ou "gif:" na frente, para mandar pelo método certo
MIDIA = {"foto": ("sendPhoto", "photo"), "video": ("sendVideo", "video"), "gif": ("sendAnimation", "animation")}


def tipo_midia(foto):
    """Diz se a mídia do post é foto, vídeo ou GIF, e devolve (tipo, valor sem o prefixo)."""
    for t in ("video", "gif"):
        if foto.startswith(t + ":"):
            return t, foto[len(t) + 1:]
    ext = foto.split("?")[0].lower().rsplit(".", 1)[-1] if "." in foto else ""
    if ext in ("mp4", "mov", "webm", "m4v"):
        return "video", foto
    if ext == "gif":
        return "gif", foto
    return "foto", foto


def tipo_post(p):
    """post (texto com foto), artigo (mensagem rica) ou enquete."""
    return (p.get("dados") or {}).get("tipo") or "post"


def mensagem_rica(p, legenda=None):
    """O artigo no formato do Telegram (InputRichMessage) e o arquivo da capa, se ela veio do computador."""
    html_ = legenda if legenda is not None else p["legenda"]
    capa = (p.get("dados") or {}).get("capa") or ""
    rica, arquivos = {"html": html_}, None
    if capa:
        tipo, valor = tipo_midia(capa)
        tag = "video" if tipo in ("video", "gif") else "img"
        if valor.startswith("uploads/") and garantir_upload(valor).exists():
            ref = "video" if tag == "video" else "photo"
            rica["media"] = [{"id": "capa", "media": {"type": ref, "media": "attach://capa"}}]
            arquivos = {"capa": open(PASTA / valor, "rb")}
            src = f"tg://{ref}?id=capa"
        else:
            src = valor
        rica["html"] = (f'<video src="{src}"></video>' if tag == "video" else f'<img src="{src}"/>') + html_
    return rica, arquivos


# ---------- artigo em "Leitura rápida" (página do Telegraph) ----------
REPO_RAW = "https://raw.githubusercontent.com/manoelmigueis/robo-telegram/main/"
# tag do editor -> tag que o Telegraph aceita (None = some a tag, fica o texto)
TELEGRAPH = {"h1": "h3", "h2": "h3", "h3": "h3", "h4": "h4", "h5": "h4", "h6": "h4", "p": "p", "br": "br", "hr": "hr",
             "b": "b", "strong": "b", "i": "i", "em": "i", "u": "u", "ins": "u", "s": "s", "strike": "s", "del": "s",
             "a": "a", "code": "code", "pre": "pre", "blockquote": "blockquote", "aside": "aside", "cite": "i",
             "ul": "ul", "ol": "ol", "li": "li", "figure": "figure", "figcaption": "figcaption", "img": "img",
             "video": "video", "footer": "p", "tr": "p", "caption": "p", "summary": "b", "details": "p",
             "tg-math": "code", "tg-math-block": "pre", "tg-button-row": "p", "tg-collage": "figure", "tg-slideshow": "figure"}
VAZIAS = {"br", "hr", "img", "input", "video", "audio", "tg-map", "tg-document"}


def garantir_upload(valor):
    """Arquivo de uploads/ que ainda não chegou nesta cópia (o robô baixou o código antes do painel subir a mídia):
    busca no GitHub e guarda. Devolve o caminho local."""
    local = PASTA / valor
    if local.exists() or not valor.startswith("uploads/"):
        return local
    for tentativa in range(3):
        try:
            r = requests.get(REPO_RAW + valor, timeout=60)
            if r.ok and r.content:
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(r.content)
                print(f"[mídia] {valor} baixada do GitHub")
                return local
        except requests.RequestException as e:
            print(f"[mídia] {e}")
        time.sleep(3 * (tentativa + 1))
    return local


def _url_publica(src):
    return REPO_RAW + src if src.startswith("uploads/") else src


def telegraph_nos(h):
    """Converte o HTML do artigo nos nós do Telegraph. Devolve (título, nós)."""
    from html.parser import HTMLParser

    raiz = {"children": []}
    pilha = [raiz]

    def poe(no):
        pilha[-1]["children"].append(no)

    class Leitor(HTMLParser):
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "input" and a.get("type") == "checkbox":
                return poe("☑ " if "checked" in a else "☐ ")
            if tag in ("img", "video") and a.get("src", "").startswith("http"):
                return poe({"tag": tag, "attrs": {"src": a["src"]}})
            if tag in ("audio", "tg-document") and a.get("src", "").startswith("http"):
                return poe({"tag": "p", "children": [{"tag": "a", "attrs": {"href": a["src"]}, "children": ["📎 " + a["src"].rsplit("/", 1)[-1]]}]})
            if tag == "tg-map":
                url = f"https://maps.google.com/?q={a.get('lat')},{a.get('long')}"
                return poe({"tag": "p", "children": [{"tag": "a", "attrs": {"href": url}, "children": ["📍 Ver no mapa"]}]})
            if tag in VAZIAS:
                if tag in ("br", "hr"):
                    poe({"tag": tag})
                return
            novo = {"tag": TELEGRAPH.get(tag), "nome": tag, "children": []}
            if tag in ("a", "tg-button") and a.get("href", "").startswith(("http", "tg:")):
                novo = {"tag": "a", "nome": tag, "attrs": {"href": a["href"]}, "children": []}
            if tag in ("td", "th"):
                novo["sep"] = True
            poe(novo)
            pilha.append(novo)

        def handle_endtag(self, tag):
            if tag in VAZIAS:
                return
            for i in range(len(pilha) - 1, 0, -1):
                if pilha[i]["nome"] == tag:
                    del pilha[i:]
                    return

        def handle_data(self, d):
            poe(d)

    Leitor(convert_charrefs=True).feed(h)

    def limpo(no):  # tira o que o Telegraph não aceita e solta o texto das tags sem par
        if isinstance(no, str):
            return [no]
        filhos = [x for c in no.get("children", []) for x in limpo(c)]
        if no.get("sep") and filhos:
            filhos = filhos + [" · "]
        if filhos and filhos[-1] == " · " and not no.get("sep"):
            filhos = filhos[:-1]
        if not no.get("tag"):
            return filhos
        r = {"tag": no["tag"]}
        if no.get("attrs"):
            r["attrs"] = no["attrs"]
        if filhos:
            r["children"] = filhos
        return [r]

    nos = [x for c in raiz["children"] for x in limpo(c)]
    titulo = ""
    for i, n in enumerate(nos):  # o primeiro título vira o título da página
        if isinstance(n, dict) and n["tag"] in ("h3", "h4"):
            titulo = _texto(n)
            del nos[i]
            break
    if not titulo:
        titulo = (_texto({"children": nos}).strip() or "Artigo")[:80]
    return titulo[:256], nos


def _texto(no):
    return "".join(c if isinstance(c, str) else _texto(c) for c in no.get("children", []))


def pagina_telegraph(p, html_):
    """Publica o artigo como página do Telegraph e devolve (link, título). Sem capa, a página fica só com o texto."""
    titulo, nos = telegraph_nos(html_)
    capa = (p.get("dados") or {}).get("capa") or ""
    if capa:
        tipo, valor = tipo_midia(capa)
        nos.insert(0, {"tag": "video" if tipo in ("video", "gif") else "img", "attrs": {"src": _url_publica(valor)}})
    nome = (p.get("dados") or {}).get("autor") or CONFIG.get("telegraph_autor", "")

    def api(metodo, **d):
        r = requests.post(f"https://api.telegra.ph/{metodo}", data=d, timeout=40).json()
        if not r.get("ok"):
            raise RuntimeError(f"Telegraph recusou {metodo}: {r.get('error')}")
        return r["result"]

    # conta nova por página: o token não fica guardado em lugar nenhum (o repositório é público)
    conta = api("createAccount", short_name="robo", author_name=nome[:128])
    pag = api("createPage", access_token=conta["access_token"], title=titulo, author_name=nome[:128],
              content=json.dumps(nos, ensure_ascii=False), return_content="false")
    return pag["url"], titulo


def artigo_leitura(p, legenda):
    """Publica a página e devolve (link, texto do chat). No chat vai o link (o Telegram mostra capa, título
    e o botão Leitura rápida) e, embaixo, as tags do canal, que o legenda_do_canal pôs no fim do artigo."""
    m = re.search(r"<p>((?:#\w+\s*)+)</p>\s*$", legenda)
    tags = m.group(1).strip() if m else ""
    url, _ = pagina_telegraph(p, legenda[:m.start()] if m else legenda)
    return url, url + (f"\n\n{tags}" if tags else "")


def leitura_rapida(p):
    return (p.get("dados") or {}).get("formato") == "leitura"  # artigo antigo, sem formato, foi no chat


def enviar(chat, p, teclado=None):
    """Manda um post para um chat. Devolve (message_id, file_id da mídia ou None)."""
    extra = {"parse_mode": "HTML"}
    if teclado:
        extra["reply_markup"] = teclado
    elif p["botoes"]:
        extra["reply_markup"] = {"inline_keyboard": p["botoes"]}
    tipo = tipo_post(p)
    if tipo == "enquete":
        extra.pop("parse_mode")
        r = tg("sendPoll", chat_id=chat, **p["dados"]["enquete"], **extra)
        return r["message_id"], None
    if tipo == "artigo" and leitura_rapida(p):
        url, texto = artigo_leitura(p, p["legenda"])
        r = tg("sendMessage", chat_id=chat, text=texto, link_preview_options={"url": url, "prefer_large_media": True}, **extra)
        return r["message_id"], None
    if tipo == "artigo":
        extra.pop("parse_mode")
        rica, arquivos = mensagem_rica(p)
        try:
            r = tg("sendRichMessage", arquivos=arquivos, chat_id=chat, rich_message=rica, **extra)
        finally:
            for f in (arquivos or {}).values():
                f.close()
        return r["message_id"], None
    foto = p.get("foto") or ""
    if foto:
        try:
            tipo, valor = tipo_midia(foto)
            metodo, campo = MIDIA[tipo]
            if tipo == "video":
                extra["supports_streaming"] = True
            if valor.startswith("uploads/"):
                with open(garantir_upload(valor), "rb") as f:
                    r = tg(metodo, arquivos={campo: f}, chat_id=chat, caption=p["legenda"], **extra)
            else:
                r = tg(metodo, chat_id=chat, caption=p["legenda"], **{campo: valor}, **extra)
            if tipo == "foto":
                return r["message_id"], r["photo"][-1]["file_id"]
            m = r.get(campo) or r.get("document") or {}
            return r["message_id"], (f"{tipo}:{m['file_id']}" if m.get("file_id") else None)
        except RuntimeError as e:
            if "caption is too long" in str(e):
                raise
            print(f"[mídia] {e}. Mando sem a foto/vídeo.")
    if p.get("origem") in ("livro", "oferta"):
        extra["link_preview_options"] = {"is_disabled": True}
    r = tg("sendMessage", chat_id=chat, text=p["legenda"], **extra)
    return r["message_id"], None


def apagar(chat, message_id):
    tg("deleteMessage", chat_id=chat, message_id=int(message_id))


def fixar(chat, message_id, sim=True):
    """Fixa (ou desafixa) a mensagem no topo do canal, sem tocar o aviso para os membros."""
    if sim:
        tg("pinChatMessage", chat_id=chat, message_id=int(message_id), disable_notification=True)
    else:
        tg("unpinChatMessage", chat_id=chat, message_id=int(message_id))


def _copia_teste(chat, mid, admin):
    """Copia a mensagem para o seu privado (sem som) e apaga a cópia. Devolve "ok", "servico" ou "nada"."""
    try:
        r = tg("copyMessage", chat_id=admin, from_chat_id=chat, message_id=int(mid), disable_notification=True)
    except RuntimeError as e:
        t = str(e).lower()
        if "can't be copied" in t or "cannot be copied" in t:
            return "servico"
        return "nada"
    try:
        tg("deleteMessage", chat_id=admin, message_id=r["message_id"])
    except RuntimeError:
        pass
    return "ok"


def apagar_aviso_fixado(chat, mid_fixado, depois_de=None, tentativas=3):
    """Apaga o aviso "fulano fixou uma mensagem" que o Telegram põe no canal.
    O aviso é a mensagem logo depois da última que se conhece; só apaga se for mesmo um aviso
    (aviso do Telegram não pode ser copiado, post de verdade pode)."""
    admin = estado().get("admin")
    if not admin:
        return False
    if _copia_teste(chat, mid_fixado, admin) != "ok":
        return False  # canal que não deixa copiar nada: não dá para ter certeza, então não mexe
    inicio = int(depois_de or mid_fixado)
    for mid in range(inicio + 1, inicio + 1 + tentativas):
        if _copia_teste(chat, mid, admin) == "servico":
            try:
                tg("deleteMessage", chat_id=chat, message_id=mid)
                return True
            except RuntimeError as e:
                print(f"[aviso fixado] {chat}: {e}")
                return False
    return False


def criar_convites(p):
    """Anúncio escrito por você com link de um canal do robô: cria um convite só dele em cada canal citado.
    Quem entra pelo convite fica contado no anúncio. Guarda em dados["convites"] = {nome: link}."""
    if p.get("origem") != "manual":
        return
    dados = p.get("dados") or {}
    convites = dict(dados.get("convites") or {})
    meus = {str(c["chat"]).lstrip("@").lower() for c in banco.canais() if str(c["chat"]).startswith("@")}
    faltam = (metricas.canais_nos_links(p.get("legenda"), p.get("botoes")) & meus) - set(convites)
    for nome in sorted(faltam):
        try:
            r = tg("createChatInviteLink", chat_id="@" + nome, name=f"anuncio {p['id']}")
            convites[nome] = r["invite_link"]
        except Exception as x:  # sem permissão de convidar: o link fica como estava
            print(f"[convite] @{nome}: {x}")
    if convites != (dados.get("convites") or {}):
        p["dados"] = {**dados, "convites": convites}
        banco.mudar_post(p["id"], dados=p["dados"])


def editar_envio(e, p, canal):
    """Troca o texto e o botão de um post que já está no canal."""
    criar_convites(p)
    legenda, botoes = metricas.links_rastreados(p, canal, legenda_do_canal(p, canal), p["botoes"])
    teclado = {"inline_keyboard": botoes or []}
    tipo = tipo_post(p)
    if tipo == "enquete":
        raise RuntimeError("enquete já enviada não muda. Apague e crie outra.")
    try:
        if tipo == "artigo" and leitura_rapida(p):  # página nova com o texto editado; a mensagem passa a apontar para ela
            url, texto = artigo_leitura(p, legenda)
            tg("editMessageText", chat_id=e["chat"], message_id=int(e["message_id"]), text=texto,
               parse_mode="HTML", link_preview_options={"url": url, "prefer_large_media": True}, reply_markup=teclado)
        elif tipo == "artigo":
            rica, arquivos = mensagem_rica(p, legenda)
            if arquivos:  # a capa já está no canal: na edição ela fica como está
                for f in arquivos.values():
                    f.close()
                raise RuntimeError("artigo com capa do computador não muda depois de enviado. Apague e crie outro.")
            tg("editMessageText", chat_id=e["chat"], message_id=int(e["message_id"]), rich_message=rica, reply_markup=teclado)
        elif p.get("foto"):
            tg("editMessageCaption", chat_id=e["chat"], message_id=int(e["message_id"]), caption=legenda,
               parse_mode="HTML", reply_markup=teclado)
        else:
            tg("editMessageText", chat_id=e["chat"], message_id=int(e["message_id"]), text=legenda,
               parse_mode="HTML", reply_markup=teclado)
    except RuntimeError as x:
        if "not modified" not in str(x):
            raise


def pausa_total():
    """Tudo pausado: nem automático, nem agendados, nem inglês e renda."""
    return bool(estado().get("pausa_total"))


def soltar_agendados():
    """Ao tirar a pausa geral: os agendados manuais que passaram da hora saem agora, todos de uma vez.
    Livros e ofertas agendados saem na próxima rodada da nuvem (ela confere o preço na Amazon)."""
    agora_txt = banco.agora()
    feitos = 0
    for p in banco.posts(status=("agendado",)):
        if p["agendado_para"] and p["agendado_para"] <= agora_txt and p["origem"] == "manual":
            if publicar_seguro(p["id"], conferir=False):
                feitos += 1
    try:
        import central
        for n in ("ingles", "renda", "prompts"):
            try:
                feitos += central.postar_agendados(n)
            except Exception as x:
                print(f"[pausa] agendados de {n}: {x}")
    except Exception as x:
        print(f"[pausa] central: {x}")
    return feitos


def ler_link(link):
    """t.me/canal/123 ou t.me/c/123456/789  ->  (chat, message_id)"""
    m = re.search(r"t\.me/c/(\d+)/(\d+)", link)
    if m:
        return f"-100{m.group(1)}", int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]{4,})/(\d+)", link)
    if m:
        return f"@{m.group(1)}", int(m.group(2))
    raise ValueError("Não entendi o link. Use o link da mensagem, tipo https://t.me/canal/123")


def legenda_do_canal(p, canal):
    """Troca o @ da assinatura pelo do canal e soma as tags próprias dele (cabendo no limite)."""
    legenda = p["legenda"]
    assinatura = (canal.get("assinatura") or "").strip() or (canal["chat"] if canal["chat"].startswith("@") else "")
    padrao = CONFIG.get("canal_assinatura", "")
    if assinatura and padrao and padrao in legenda:
        legenda = legenda.replace(f"📚: {padrao}", f"📚: {assinatura}")
    tags = " ".join(t if t.startswith("#") else "#" + t for t in (canal.get("tags") or "").split() if t.strip("#"))
    if escritor.estrangeiro(p.get("dados") or {}):
        tags = ""  # livro em outro idioma: as tags do canal são em português, ficam de fora
    tipo = tipo_post(p)
    if tipo == "enquete":
        return legenda
    if tipo == "artigo":
        return legenda + (f"<p>{tags}</p>" if tags and len(legenda) + len(tags) + 7 <= 32768 else "")
    limite = 1024 if p.get("foto") else 4096
    if tags and len(legenda) + len(tags) + 2 <= limite:
        legenda = legenda.rstrip() + ("\n\n" if "\n#" not in legenda[-300:] else " ") + tags
    return legenda


# ---------- publicar ----------
def ainda_vale(dados):
    """Confere na Amazon antes de postar livro/oferta. Na dúvida, não posta.
    Livro: atualiza 'preco' em dados (o livro pode ter saído do grátis)."""
    try:
        import garimpeiro
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            nav = p.chromium.launch()
            pagina = nav.new_page(locale="pt-BR")
            if dados.get("tipo") == "oferta":
                ok = garimpeiro.conferir_oferta(pagina, dados)  # atualiza o preço
            else:
                ok = garimpeiro.conferir_livro(pagina, dados)
            nav.close()
        return ok
    except Exception as e:
        print(f"[conferência] não consegui conferir {dados.get('asin')}: {e}")
        return False


def alvos_do_post(p, canais_lista=None):
    """Canais que recebem o post. canais_lista limita (ex.: só os canais cujo horário chegou)."""
    if p["canais"]:
        alvos = [c for c in banco.canais() if c["id"] in p["canais"]]
    else:  # automático: só os canais que recebem esse tipo (livro / oferta)
        alvos = [c for c in banco.canais(so_auto=True)
                 if p["origem"] == "manual" or p["origem"] in (c["recebe"] if c.get("recebe") is not None else "livro,oferta").split(",")]
    if canais_lista is not None:
        ids = {c["id"] for c in canais_lista}
        alvos = [c for c in alvos if c["id"] in ids]
    # espelhos: cada canal-alvo leva junto os canais ligados como espelho dele (só o @ muda)
    todos = {c["id"]: c for c in banco.canais()}
    ids = {c["id"] for c in alvos}
    for c in list(todos.values()):
        pai = todos.get(c.get("espelho_de"))
        if pai and pai["id"] in ids and c["id"] not in ids:
            alvos.append({**c, "_pai": pai["chat"]})
            ids.add(c["id"])
    return alvos


def horarios_do_canal(c):
    """Horários próprios do canal; vazio = usa os horários gerais."""
    proprios = sorted(set(re.findall(r"\b\d{2}:\d{2}\b", c.get("horarios") or "")))
    return proprios or list(opcao("horarios") or [])


def proxima_hora():
    """Próximo horário automático entre todos os canais ligados."""
    hora = banco.agora()[11:]
    todos = sorted({h for c in banco.canais(so_auto=True) for h in horarios_do_canal(c)})
    return next((h for h in todos if h > hora), todos[0] if todos else "")


# painel da nuvem: quem quiser acompanhar a postagem canal por canal põe uma função aqui
progresso = None


def _progresso(total, feitos):
    if progresso:
        try:
            progresso({"total": total, "canais": feitos})
        except Exception as x:
            print(f"[progresso] {x}")


def publicar(pid, conferir=True, so_canais=None, so_gratis=False, forcar=False):
    """Publica o post nos canais dele (ou só em so_canais). Devolve quantos receberam.
    so_gratis: livro que saiu do grátis volta para o fim da fila em vez de ser postado.
    forcar: você mandou postar pelo painel: posta mesmo se a conferência na Amazon falhar."""
    p = banco.post(pid)
    if not p or p["status"] in ("postado", "cancelado"):
        return 0
    if p["origem"] in ("livro", "oferta") and conferir:
        ok = ainda_vale(p["dados"])
        if not ok and p["origem"] == "livro" and (p["dados"].get("preco") or 0) > 0 and so_gratis:
            banco.mudar_post(pid, dados=p["dados"])  # guarda o preço novo: fica atrás dos grátis
            print(f"[fila] #{pid} saiu do grátis, fica para depois: {p['titulo'][:50]}")
            return 0
        if not ok and p["origem"] == "livro" and (p["dados"].get("preco") or 0) > 0:
            # saiu do grátis: posta mesmo assim (o link tem a tag), com o preço de agora e sem "GRÁTIS"
            p["legenda"] = escritor.legenda(p["dados"])
            p["botoes"] = [escritor.botao(p["dados"])]
            banco.mudar_post(pid, legenda=p["legenda"], botoes=p["botoes"], dados=p["dados"])
        elif not ok and not forcar:
            banco.mudar_post(pid, status="expirou")
            return 0
        if p["origem"] == "oferta":
            p["legenda"] = escritor.legenda(p["dados"])
            banco.mudar_post(pid, legenda=p["legenda"], dados=p["dados"])
        elif p["origem"] == "livro" and p["dados"].pop("sem_conferir", False):
            # entrou na fila só com os dados da lista: agora que a página foi lida, escreve o texto completo
            escritor.escrever([p["dados"]])
            p["legenda"] = escritor.legenda(p["dados"])
            p["botoes"] = [escritor.botao(p["dados"])]
            p["foto"] = p["dados"].get("capa") or p["foto"]
            banco.mudar_post(pid, legenda=p["legenda"], botoes=p["botoes"], foto=p["foto"], dados=p["dados"])
    if p["origem"] == "livro" and escritor.estrangeiro(p["dados"]) and p["botoes"] != [escritor.botao(p["dados"])]:
        # livro em outro idioma que entrou na fila com o texto antigo (em português): reescreve tudo no idioma dele
        escritor.escrever([p["dados"]])
        p["legenda"] = escritor.legenda(p["dados"])
        p["botoes"] = [escritor.botao(p["dados"])]
        banco.mudar_post(pid, legenda=p["legenda"], botoes=p["botoes"], dados=p["dados"])
    if p["origem"] == "livro" and p["status"] == "fila" and not p["dados"].get("aprovado"):
        motivo = motivo_revisar(p["dados"])
        if motivo:
            p["dados"]["motivo_revisao"] = motivo
            banco.mudar_post(pid, status="revisar", dados=p["dados"])
            avisar(f"🔎 Segurei para sua aprovação ({motivo}): {p['titulo'][:60]}")
            return 0
    alvos = alvos_do_post(p, so_canais)
    horas = p["expira_horas"] if p["expira_horas"] is not None else (
        opcao("expira_auto_horas") if p["origem"] != "manual" else None)
    expira_em = None
    if horas:
        expira_em = (datetime.now(banco.FUSO) + timedelta(hours=float(horas))).strftime("%Y-%m-%d %H:%M")
    saida = (p.get("dados") or {}).get("saida_em")
    if saida:  # hora certa de sair do ar, escolhida no painel
        if saida <= banco.agora():
            banco.mudar_post(pid, status="cancelado", erro="A hora de sair do ar já tinha passado.")
            return 0
        expira_em = saida
    fixa = bool((p.get("dados") or {}).get("fixar"))
    enviados, erros, feitos = 0, [], []
    _progresso(len(alvos), feitos)
    criar_convites(p)
    textos = {c["id"]: metricas.links_rastreados(p, c, legenda_do_canal(p, c), p["botoes"]) for c in alvos}

    def _um(canal, foto):
        """Só fala com o Telegram (pode rodar junto com outros canais). Devolve mid, file_id, fixou, erro."""
        leg, bts = textos[canal["id"]]
        with arroba_trocado(canal.get("_pai"), canal["chat"]):  # espelho: o @ do pai vira o dele
            mid, file_id = enviar(canal["chat"], {**p, "foto": foto, "legenda": leg, "botoes": bts})
        fixou, aviso = False, None
        if fixa:
            try:
                fixar(canal["chat"], mid)
                fixou = True
                apagar_aviso_fixado(canal["chat"], mid)
            except Exception as x:
                aviso = f"{canal['nome']}: postou, mas não fixou ({x})"
        return mid, file_id, fixou, aviso

    def _guardar(canal, res):
        nonlocal enviados
        mid, file_id, fixou, aviso = res
        eid = banco.novo_envio(pid, canal, mid, expira_em)
        enviados += 1
        if fixou:
            banco.sql("UPDATE envios SET fixado=1 WHERE id=?", (eid,))
        if aviso:
            erros.append(aviso)
        feitos.append({"nome": canal["nome"], "ok": True, "aviso": aviso})
        _progresso(len(alvos), feitos)

    def _falhou(canal, e):
        erros.append(f"{canal['nome']}: {e}")
        feitos.append({"nome": canal["nome"], "ok": False, "erro": str(e)[:200]})
        _progresso(len(alvos), feitos)

    resto = list(alvos)
    while resto and p.get("foto") and str(p["foto"]).startswith("uploads/"):
        canal = resto.pop(0)  # a foto do computador sobe uma vez; os outros canais reaproveitam
        try:
            res = _um(canal, p["foto"])
            _guardar(canal, res)
            if res[1]:
                p["foto"] = res[1]
                banco.mudar_post(pid, foto=res[1])
        except Exception as e:
            _falhou(canal, e)
    if resto:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as grupo:
            futuros = [(c, grupo.submit(_um, c, p.get("foto"))) for c in resto]
            for canal, fut in futuros:
                try:
                    _guardar(canal, fut.result())
                except Exception as e:
                    _falhou(canal, e)
    banco.mudar_post(pid, status="postado" if enviados else "erro", erro="; ".join(erros) or None)
    if enviados and p["origem"] == "livro":  # conta os grátis desde o último pago (regra 80/20)
        pago = (p["dados"].get("preco") or 0) > 0
        mudar_estado(gratis_desde_pago=0 if pago else estado().get("gratis_desde_pago", 0) + 1)
    print(f"[postado] #{pid} em {enviados} canal(is) {p['titulo'][:50]}")
    return enviados


def gratis_nos_dados(p):
    """Livro que, pela última conferência, ainda está de graça."""
    return p["origem"] == "livro" and not ((p.get("dados") or {}).get("preco") or 0)


def proximo_automatico(canais_lista=None):
    """Escolhe o próximo da fila: livro, ou às vezes uma oferta (nunca duas seguidas).
    Com canais_lista, só vale post que vai para algum desses canais."""
    segurar_sensiveis()
    # livro antigo não é descartado: continua na fila e é conferido na Amazon na hora de postar
    fila = banco.posts(status=("fila",))
    # escrito por você vem na ordem em que entrou; livro e oferta do garimpo, o mais novo primeiro
    fila.sort(key=lambda p: (0, p["id"]) if p["origem"] == "manual" else (1, -p["id"]))
    if canais_lista is not None:
        fila = [p for p in fila if alvos_do_post(p, canais_lista)]
    livros = [p for p in fila if p["origem"] in ("livro", "manual")]
    livros.sort(key=lambda p: 0 if p["origem"] == "manual" or gratis_nos_dados(p) else 1)  # grátis primeiro
    # a cada N livros grátis, um best-seller pago (o pago é o que dá comissão): 80% grátis, 20% pago
    pagos = [p for p in livros if p["origem"] == "livro" and not gratis_nos_dados(p)]
    if pagos and livros[0]["origem"] != "manual" and \
            estado().get("gratis_desde_pago", 0) >= CONFIG.get("gratis_por_pago", 4):
        livros = pagos + [p for p in livros if p not in pagos]
    ofertas = [p for p in fila if p["origem"] == "oferta"] if CONFIG.get("tag_afiliado_br") else []
    if not livros:  # sem livro na fila: oferta mesmo que a última tenha sido oferta
        return ofertas[0] if ofertas else None
    if ofertas and estado().get("ultimo_tipo") != "oferta" and random.random() < CONFIG["oferta_chance"]:
        return ofertas[0]
    return livros[0]


def postar_proximo(canais_lista=None):
    while True:
        p = proximo_automatico(canais_lista)
        if not p:
            if garimpar_em_segundo_plano():  # fila vazia: já busca livros e ofertas novos
                avisar("A fila acabou. Já estou garimpando livros e ofertas novos (uns 20 minutos).")
            else:
                avisar("A fila acabou. Mande /garimpar ou use o painel.")
            return False
        if publicar_seguro(p["id"], so_canais=canais_lista, so_gratis=gratis_nos_dados(p)):
            mudar_estado(ultimo_tipo=p["origem"])
            return True


# ---------- garimpo ----------
# Livros que esperam o dono aprovar antes de entrar na fila automática.
# O texto é comparado sem acento e em minúsculas.
REVISAR = [
    ("romance LGBT", re.compile(
        r"\bgays?\b|\blgbt|\bqueer\b|\bhomossex|\bhomoafet|\bhomoerot|\blesbic|\blesbian|\bsafic|\bsapphic|"
        r"\bbissex|\bbisexual|\bm/m\b|\bmm romance|\bboys? love\b|\byaoi\b|\byuri\b|\bmpreg\b|\bomegaverse\b|"
        r"\btransgener|\btransex|\bdrag queen|dois homens|(?:romance|amor|paixao) entre (?:homens|mulheres)|\btwo men\b|\bmlm\b|\bwlw\b")),
    ("conteúdo erótico", re.compile(
        r"\berotic|\berotism|\bhot\b|\+ ?18\b|\b18 ?\+|\bexplicit|\bsexo\b|\bsexual|\bsexy\b|\bsex\b|\bbdsm\b|"
        r"\bdominador|\bdominante\b|\bsubmiss|\bsadomas|\bfetich|\bfetish|\btabu\b|\btaboo\b|\bharem\b|"
        r"\bsmut\b|\bsteamy\b|\bspicy\b|\bpicante|\bsensual|\bluxuria|\bmenage|\borgia|\bhentai\b|"
        r"conteudo adulto|para adultos|maiores de 18|mais de 18|\bmais 18\b|menores de 18|proibido para menores|"
        r"\bnsfw\b|\bporno|\bputaria|\bsafad|\btesao\b|\bgemid|\borgasm|\btransar|\bfoder\b|\bnudez\b|"
        r"\blibido\b|\blasciv|\bdepravad|\bproibidao|\bxxx\b|\bcontos? (?:quentes|adultos|proibidos)|\bdark romance\b|romance quente|cenas quentes")),
]


def motivo_revisar(dados):
    """Diz por que o livro precisa de aprovação (ou "" se pode ir direto para a fila)."""
    import unicodedata
    texto = " ".join(str(dados.get(k) or "") for k in
                     ("titulo", "titulo_completo", "titulo_curto", "descricao", "sobre", "texto_post", "categoria"))
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    for nome, regra in REVISAR:
        achou = regra.search(texto)
        if achou:
            return f"{nome} (“{achou.group(0).strip()}”)"
    return ""


def segurar_sensiveis():
    """Tira da fila os livros que pedem aprovação. Devolve quantos foram segurados agora."""
    n = 0
    for p in banco.posts(status=("fila",), limite=1000):
        d = p.get("dados") or {}
        if p["origem"] != "livro" or d.get("aprovado"):
            continue
        motivo = motivo_revisar(d)
        if motivo:
            d["motivo_revisao"] = motivo
            banco.mudar_post(p["id"], status="revisar", dados=d)
            print(f"[revisar] #{p['id']} {motivo}: {p['titulo'][:50]}")
            n += 1
    if n:
        avisar(f"🔎 {n} livro(s) esperando sua aprovação no painel (Agenda > Esperando aprovação).")
    return n


def encher_fila():
    """Pega o último garimpo e transforma em posts na fila."""
    def ultimo(padrao):
        arquivos = sorted((PASTA / "garimpo").glob(padrao))
        return json.loads(arquivos[-1].read_text(encoding="utf-8")) if arquivos else []
    livros = ultimo("????-??-??.json")
    for l in livros:
        l.setdefault("tipo", "livro")
    conhecidos = banco.asins_conhecidos()
    novos = [i for i in livros + ultimo("????-??-?? ofertas.json") if i["asin"] not in conhecidos]
    escritor.escrever(novos)
    for i in novos:
        banco.novo_post(i["tipo"], escritor.legenda(i), foto=i.get("capa", ""),
                        botoes=[escritor.botao(i)], asin=i["asin"],
                        titulo=i.get("titulo") or i.get("titulo_curto") or i.get("titulo_completo", ""),
                        dados=i)
    segurar_sensiveis()
    return len(novos)


def garimpar_em_segundo_plano():
    if _garimpando.is_set():
        return False

    def trabalho():
        _garimpando.set()
        try:
            import garimpeiro
            avisar("⛏ Garimpando livros e ofertas (uns 20 minutos)...")
            garimpeiro.garimpar_tudo()
            n = encher_fila()
            avisar(f"🗂 {n} posts novos na fila.")
        except Exception as e:
            avisar(f"⚠️ O garimpo falhou: {e}")
        finally:
            _garimpando.clear()
    threading.Thread(target=trabalho, daemon=True).start()
    return True


# ---------- conversa com o dono no Telegram ----------
_publicando = threading.Lock()  # nunca dois "publicar" ao mesmo tempo (evita post duplicado)


def publicar_seguro(pid, conferir=True, so_canais=None, so_gratis=False, forcar=False):
    with _publicando:
        return publicar(pid, conferir, so_canais, so_gratis, forcar)


def em_paralelo(funcao, *args):
    threading.Thread(target=funcao, args=args, daemon=True).start()


def resumo():
    conta = {}
    for p in banco.posts(limite=1000):
        conta[p["status"]] = conta.get(p["status"], 0) + 1
    e = estado()
    fila = banco.posts(status=("fila",))
    livros = sum(1 for p in fila if p["origem"] == "livro")
    ofertas = sum(1 for p in fila if p["origem"] == "oferta")
    agendados = banco.posts(status=("agendado",))
    hora = banco.agora()[11:]
    proxima = proxima_hora() or "—"
    linhas = [
        "🤖 <b>Painel do robô</b>",
        "",
        ("⏸ Automático <b>pausado</b>" if e.get("pausado") else f"▶️ Automático <b>ligado</b> · próximo às {proxima}"),
        ("✋ Aprovação <b>ligada</b>: eu te mostro antes de postar" if e.get("aprovacao")
         else "⚡ Aprovação desligada: posto sozinho"),
        "",
        f"🗂 Na fila: <b>{len(fila)}</b> ({livros} livros, {ofertas} ofertas)",
        f"🗓 Agendados: <b>{len(agendados)}</b>",
        f"📣 Já postados: <b>{conta.get('postado', 0)}</b>",
        f"📡 Canais: {', '.join(c['nome'] for c in banco.canais()) or 'nenhum'}",
    ]
    if _garimpando.is_set():
        linhas += ["", "⛏ Garimpando agora..."]
    return "\n".join(linhas)


def teclado_menu():
    e = estado()
    linhas = [
        [{"text": "👀 Ver a fila", "callback_data": "v:0"}, {"text": "🚀 Postar agora", "callback_data": "e:p"}],
        [{"text": "▶️ Ligar automático" if e.get("pausado") else "⏸ Pausar automático", "callback_data": "m:pausa"},
         {"text": "⛏ Garimpar agora", "callback_data": "e:g"}],
        [{"text": "✋ Aprovação: " + ("ligada" if e.get("aprovacao") else "desligada"), "callback_data": "m:aprov"},
         {"text": "🔄 Atualizar", "callback_data": "m:menu"}],
    ]
    if e.get("painel_url"):
        linhas.append([{"text": "📲 Abrir painel completo", "web_app": {"url": e["painel_url"]}}])
    return {"inline_keyboard": linhas}


def tela_escolha(tipo):
    """Tela para marcar os canais do ⛏ Garimpar (tipo g) ou do 🚀 Postar agora (tipo p)."""
    import alvos
    ops = alvos.GARIMPOS if tipo == "g" else alvos.opcoes_postar()
    marcados = [k for k in estado().get("escolha_" + tipo, []) if k in ops]
    botoes = [{"text": ("✅ " if k in marcados else "▫️ ") + nome, "callback_data": f"e:{tipo}:{k}"} for k, nome in ops.items()]
    linhas = [botoes[i:i + 2] for i in range(0, len(botoes), 2)]
    linhas.append([{"text": "☑️ Marcar todos", "callback_data": f"e:{tipo}:*"},
                   {"text": "🔲 Limpar", "callback_data": f"e:{tipo}:-"}])
    verbo = "⛏ Garimpar" if tipo == "g" else "🚀 Postar"
    linhas.append([{"text": f"{verbo} nos marcados ({len(marcados)})", "callback_data": f"e:{tipo}:ok"},
                   {"text": "🏠 Menu", "callback_data": "m:menu"}])
    texto = ("⛏ <b>Garimpar agora</b>\nMarque o que buscar e toque no botão de baixo." if tipo == "g" else
             "🚀 <b>Postar agora</b>\nMarque os canais. Sai 1 post em cada um (o próximo da fila de cada canal).")
    return texto, {"inline_keyboard": linhas}


def escolher(cb, tipo, chave):
    """Clique na tela de escolha: marca/desmarca, todos, limpar ou executa."""
    import alvos
    ops = alvos.GARIMPOS if tipo == "g" else alvos.opcoes_postar()
    marcados = [k for k in estado().get("escolha_" + tipo, []) if k in ops]
    if chave == "ok":
        if not marcados:
            return responder(cb, "Marque pelo menos um.", True)
        responder(cb, "⏳ Começando...")
        funcao = alvos.garimpar if tipo == "g" else alvos.postar
        titulo = "⛏ Garimpo" if tipo == "g" else "🚀 Postar agora"
        em_paralelo(lambda: avisar(f"<b>{titulo}</b>\n" + "\n".join(funcao(marcados))))
        return
    if chave == "*":
        marcados = list(ops)
    elif chave == "-":
        marcados = []
    elif chave in ops:
        marcados = [k for k in marcados if k != chave] if chave in marcados else marcados + [chave]
    mudar_estado(**{"escolha_" + tipo: marcados})
    responder(cb)
    texto, teclado = tela_escolha(tipo)
    try:
        tg("editMessageText", chat_id=cb["message"]["chat"]["id"], message_id=cb["message"]["message_id"],
           text=texto, parse_mode="HTML", reply_markup=teclado)
    except RuntimeError as e:
        if "not modified" not in str(e):
            tg("sendMessage", chat_id=cb["message"]["chat"]["id"], text=texto, parse_mode="HTML", reply_markup=teclado)


def menu(chat, editar=None):
    dados = dict(chat_id=chat, text=resumo(), parse_mode="HTML", reply_markup=teclado_menu())
    if editar:
        try:
            return tg("editMessageText", message_id=editar, **dados)
        except RuntimeError as e:
            if "not modified" in str(e):
                return None
    return tg("sendMessage", **dados)


def controles(p, posicao=""):
    """Botões do post + botões de controle embaixo da prévia."""
    return {"inline_keyboard": list(p["botoes"]) + [
        [{"text": "✅ Publicar agora", "callback_data": f"p:{p['id']}"},
         {"text": "⏭ Próximo" + posicao, "callback_data": f"v:{p['id']}"}],
        [{"text": "❌ Tirar da fila", "callback_data": f"d:{p['id']}"},
         {"text": "🏠 Menu", "callback_data": "m:menu"}],
    ]}


def mostrar_previa(chat, depois_de=0, p=None, aviso=""):
    """Manda a prévia do post exatamente como vai sair, com os botões de controle."""
    fila = banco.posts(status=("fila",))
    if p is None:
        ids = [x["id"] for x in fila]
        resto = fila
        if depois_de in ids:
            i = ids.index(depois_de)
            resto = fila[i + 1:] + fila[:i]  # dá a volta na fila
        if not resto:
            tg("sendMessage", chat_id=chat, text="🗂 A fila está vazia. Toque em ⛏ Garimpar agora.",
               reply_markup=teclado_menu())
            return
        p = resto[0]
    n = next((i + 1 for i, x in enumerate(fila) if x["id"] == p["id"]), 0)
    posicao = f" ({n}/{len(fila)})" if n else ""
    if aviso:
        tg("sendMessage", chat_id=chat, text=aviso, parse_mode="HTML")
    enviar(chat, p, teclado=controles(p, posicao))


def trocar_botoes(cb, texto, pid=None):
    linhas = [[{"text": texto, "callback_data": "x"}]]
    if pid:
        linhas.append([{"text": "⏭ Ver o próximo", "callback_data": f"v:{pid}"},
                       {"text": "🏠 Menu", "callback_data": "m:menu"}])
    try:
        tg("editMessageReplyMarkup", chat_id=cb["message"]["chat"]["id"],
           message_id=cb["message"]["message_id"], reply_markup={"inline_keyboard": linhas})
    except Exception as e:
        print(f"[botões] {e}")


def responder(cb, texto="", alerta=False):
    try:
        tg("answerCallbackQuery", callback_query_id=cb["id"], text=texto[:190], show_alert=alerta)
    except Exception:
        pass


def tratar_botao(cb):
    chat = cb["message"]["chat"]["id"]
    if cb["from"]["id"] != estado().get("admin"):
        return responder(cb, "Só o dono do robô pode usar.", True)
    acao, _, arg = cb.get("data", "").partition(":")

    if acao == "x":
        return responder(cb)
    if acao == "c":  # botões da prévia da central (inglês e renda extra)
        import central
        responder(cb, "⏳ Um instante...")
        em_paralelo(central.tratar_botao, cb, arg)
        return
    if acao == "r":  # botões da prévia do canal de renda extra
        import renda
        responder(cb, "⏳ Um instante...")
        em_paralelo(renda.tratar_botao, cb, arg)
        return
    if acao == "e":  # tela de escolher canais (garimpar / postar agora)
        tipo, _, chave = arg.partition(":")
        if tipo not in ("g", "p"):
            return responder(cb)
        if chave:
            return escolher(cb, tipo, chave)
        responder(cb)
        texto, teclado = tela_escolha(tipo)
        return tg("sendMessage", chat_id=chat, text=texto, parse_mode="HTML", reply_markup=teclado)
    if acao == "m":
        if arg == "pausa":
            pausado = not estado().get("pausado")
            mudar_estado(pausado=pausado)
            responder(cb, "⏸ Automático pausado" if pausado else "▶️ Automático ligado")
        elif arg == "aprov":
            ligada = not estado().get("aprovacao")
            mudar_estado(aprovacao=ligada)
            responder(cb, "✋ Agora eu te mostro cada post antes de sair" if ligada
                      else "⚡ Agora eu posto sozinho nos horários", True)
        elif arg == "garimpar":
            responder(cb, "⛏ Garimpando (uns 20 minutos)" if garimpar_em_segundo_plano() else "Já estou garimpando")
        elif arg == "agora":
            responder(cb, "🚀 Conferindo na Amazon e postando...")
            em_paralelo(lambda: avisar("📣 Postado." if postar_proximo() else "Nada foi postado."))
            return
        else:
            responder(cb)
        if cb["message"].get("text"):
            menu(chat, editar=cb["message"]["message_id"])
        else:
            menu(chat)
        return

    pid = int(arg or 0)
    if acao == "v":
        responder(cb)
        em_paralelo(mostrar_previa, chat, pid)
    elif acao == "p":
        p = banco.post(pid)
        if not p or p["status"] not in ("fila", "agendado"):
            responder(cb, "Esse post já saiu ou foi tirado da fila.", True)
            return trocar_botoes(cb, f"Esse já foi ({p['status'] if p else 'apagado'})", pid)
        responder(cb, "🚀 Conferindo na Amazon e publicando...")
        trocar_botoes(cb, "⏳ Publicando...")

        def trabalho():
            n = publicar_seguro(pid)
            if n:
                mudar_estado(ultimo_tipo=p["origem"])
                trocar_botoes(cb, f"✅ Publicado em {n} canal(is)", pid)
            else:
                st = (banco.post(pid) or {}).get("status")
                trocar_botoes(cb, "⌛ A promoção acabou na Amazon" if st == "expirou" else "⚠️ Não consegui postar", pid)
        em_paralelo(trabalho)
    elif acao == "d":
        banco.mudar_post(pid, status="cancelado")
        responder(cb, "❌ Tirei da fila")
        trocar_botoes(cb, "❌ Tirado da fila", pid)


# Botão verde fixo embaixo do campo de texto: qualquer texto mandado ao robô abre o menu,
# então tocar nele traz o menu de volta quando a conversa sobe e as configurações somem.
TECLADO_FIXO = {"keyboard": [[{"text": "🏠 Menu", "style": "success"}]],
                "resize_keyboard": True, "is_persistent": True}


def por_teclado_fixo(chat):
    try:
        tg("sendMessage", chat_id=chat, text="👇 Toque em 🏠 Menu sempre que quiser abrir o menu.",
           reply_markup=TECLADO_FIXO)
        mudar_estado(teclado_fixo=True)
    except RuntimeError as e:
        print(f"[teclado fixo] {e}")


def tratar_comando(texto, chat):
    if texto.startswith("/start") and not estado().get("admin"):
        mudar_estado(admin=chat)
        tg("sendMessage", chat_id=chat, text="Pronto, você é o dono deste robô.")
    if chat != estado().get("admin"):
        return
    cmd = texto.split()[0].split("@")[0].lower()
    if cmd in ("/start", "/menu") or not estado().get("teclado_fixo"):
        por_teclado_fixo(chat)
    if cmd in ("/start", "/menu", "/fila"):
        menu(chat)
    elif cmd == "/pausar":
        mudar_estado(pausado=True)
        menu(chat)
    elif cmd == "/continuar":
        mudar_estado(pausado=False)
        menu(chat)
    elif cmd == "/agora":
        avisar("🚀 Conferindo na Amazon e postando...")
        em_paralelo(lambda: avisar("📣 Postado." if postar_proximo() else "Nada foi postado."))
    elif cmd == "/proximos":
        em_paralelo(mostrar_previa, chat, 0)
    elif cmd == "/garimpar":
        garimpar_em_segundo_plano() or avisar("Já estou garimpando.")
    elif cmd == "/aprovacao":
        partes = texto.split()
        ligada = (partes[1].lower() in ("sim", "on", "liga", "ligar")) if len(partes) > 1 else not estado().get("aprovacao")
        mudar_estado(aprovacao=ligada)
        menu(chat)
    elif cmd == "/painel":
        url = estado().get("painel_url")
        if url:
            tg("sendMessage", chat_id=chat, text="📲 Toque para abrir o painel:",
               reply_markup={"inline_keyboard": [[{"text": "Abrir painel", "web_app": {"url": url}}]]})
        else:
            avisar("O painel está só no PC por enquanto: http://localhost:8800")
    else:
        menu(chat)


def botao_do_painel(url):
    """Põe o botão 'Painel' no menu do chat do dono, abrindo o painel dentro do Telegram."""
    admin = estado().get("admin")
    mudar_estado(painel_url=url)
    if not admin:
        return
    try:
        tg("setChatMenuButton", chat_id=admin,
           menu_button={"type": "web_app", "text": "Painel", "web_app": {"url": url}})
        tg("setMyCommands", commands=[
            {"command": "menu", "description": "Menu com botões"},
            {"command": "proximos", "description": "Ver e aprovar os próximos posts"},
            {"command": "agora", "description": "Postar o próximo agora"},
            {"command": "painel", "description": "Abrir o painel completo"},
            {"command": "aprovacao", "description": "Ligar/desligar aprovação antes de postar"},
            {"command": "garimpar", "description": "Garimpar agora"},
            {"command": "pausar", "description": "Pausar o automático"},
            {"command": "continuar", "description": "Ligar o automático"}])
    except Exception as e:
        print(f"[menu] {e}")


# ---------- laço principal ----------
def ciclo():
    agora_txt = banco.agora()
    hoje, hora = agora_txt[:10], agora_txt[11:]
    for p in ([] if pausa_total() else banco.posts(status=("agendado",))):
        if p["agendado_para"] and p["agendado_para"] <= agora_txt:
            publicar_seguro(p["id"])
    for e in banco.envios_vencidos():
        try:
            apagar(e["chat"], e["message_id"])
            banco.marcar_envio(e["id"], "apagado")
        except Exception as erro:
            print(f"[apagar] {erro}")
            banco.marcar_envio(e["id"], "erro_apagar")
    st = estado()
    if not opcao("posta_no_pc"):  # o robô da nuvem (GitHub) cuida de garimpar e postar
        return
    # garimpo do dia: se o PC estava desligado na hora marcada, garimpa assim que ligar
    if hora >= CONFIG["garimpo_diario"] and st.get("ultimo_garimpo") != hoje:
        mudar_estado(ultimo_garimpo=hoje)
        garimpar_em_segundo_plano()
    na_hora = [c for c in banco.canais(so_auto=True) if hora in horarios_do_canal(c)]
    if na_hora and st.get("ultimo_horario") != agora_txt and not st.get("pausado") and not st.get("pausa_total"):
        mudar_estado(ultimo_horario=agora_txt)
        if st.get("aprovacao") and st.get("admin"):
            p = proximo_automatico(na_hora)
            if p:
                mostrar_previa(st["admin"], p=p, aviso=f"⏰ <b>Hora do post das {hora}.</b> Publico este?")
            else:
                avisar("A fila acabou. Toque em ⛏ Garimpar agora no /menu.")
        else:
            postar_proximo(na_hora)


def _laco_do_relogio():
    """Horários, agendados e validade: roda à parte, para os botões responderem na hora."""
    while True:
        try:
            ciclo()
        except Exception as e:
            print(f"[relógio] {type(e).__name__}: {e}")
        time.sleep(20)


def rodar():
    print(f"Motor ligado. Horários: {' '.join(opcao('horarios'))}")
    threading.Thread(target=_laco_do_relogio, daemon=True).start()
    while True:
        try:
            for upd in tg("getUpdates", offset=estado().get("offset", 0), timeout=25,
                          allowed_updates=["message", "callback_query"]):
                mudar_estado(offset=upd["update_id"] + 1)
                try:
                    if upd.get("callback_query"):
                        tratar_botao(upd["callback_query"])
                    elif upd.get("message", {}).get("text"):
                        m = upd["message"]
                        tratar_comando(m["text"], m["chat"]["id"])
                except Exception as e:
                    print(f"[botão/comando] {type(e).__name__}: {e}")
        except requests.RequestException as e:
            print(f"[rede] {e}. Tento de novo em 15 s.")
            time.sleep(15)
        except Exception as e:  # o robô nunca cai por causa de um erro
            if "webhook" in str(e).lower():
                # Os cliques agora chegam pela Vercel e são tratados na nuvem, 24 horas.
                # O PC só olha de novo daqui a 10 minutos, caso o webhook seja desligado.
                print("[telegram] Botões e comandos estão na nuvem (webhook ligado). O PC não escuta o Telegram.")
                time.sleep(600)
                continue
            print(f"[erro] {type(e).__name__}: {e}")
            time.sleep(5)


def preparar_primeira_vez():
    """Cadastra o canal do .env e traz a fila antiga (fila.json) para o banco."""
    if not banco.canais() and os.environ.get("CANAL"):
        banco.novo_canal(os.environ["CANAL"], os.environ["CANAL"], auto=True)
    antiga = PASTA / "fila.json"
    if antiga.exists() and not banco.posts():
        for i in json.loads(antiga.read_text(encoding="utf-8")):
            status = {"aprovado": "fila", "pendente": "fila", "postado": "postado"}.get(i["status"], "cancelado")
            banco.novo_post(i["tipo"], i["legenda"], foto=i.get("capa", ""), botoes=[escritor.botao(i)],
                            asin=i["asin"], status=status,
                            titulo=i.get("titulo") or i.get("titulo_curto") or i.get("titulo_completo", ""),
                            dados=i)
        antiga.rename(PASTA / "fila-importada.json")
