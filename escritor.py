"""Escritor: monta a legenda de cada post (livro grátis ou oferta da Amazon).

Os números (preço, páginas, nota, link) vêm direto da Amazon e entram por
modelo fixo, para a IA nunca inventar nada. A IA só escreve:
  - a descrição curta e instigante;
  - o título curto (só nas ofertas);
  - as hashtags do tema.

Quem escreve, nesta ordem:
  1. API do Claude, se houver ANTHROPIC_API_KEY (e o painel não estiver em "Usar só a IA grátis");
  2. IA grátis do Google (Gemini), na nuvem, com a chave grátis do AI Studio (segredo GEMINI_API_KEY);
  3. o Claude Code instalado no PC (usa o seu plano, sem chave);
  4. sem IA: corta o começo da descrição e usa tags fixas.
"""
import html
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

CONFIG = json.loads((Path(__file__).parent / "config.json").read_text(encoding="utf-8"))

INSTRUCOES = """Você escreve posts para o canal de Telegram "Free Kindle Books" (@livrosepubpdfx),
que indica e-books grátis da Amazon e, às vezes, ofertas de produtos da Amazon.

Para cada item da lista, devolva:
- "descricao": 2 frases curtas, no máximo 220 caracteres no total, NO IDIOMA DO ITEM (campo "idioma"):
  inglês = em inglês; espanhol = em espanhol; português de portugal = em português europeu;
  qualquer outro caso = em português do Brasil.
  Livro: crie curiosidade sobre a história, sem spoiler, como um amigo indicando.
  Oferta: diga para quem o produto é bom e o principal benefício.
  Reescreva com suas palavras, não copie a descrição. Não invente nada que não esteja no texto.
  Pode terminar com 1 emoji. Não use travessão.
- "titulo_curto": só para ofertas, nome do produto em até 45 caracteres (marca + o que é). Para livros, "".
- "tags": de 4 a 6 hashtags no mesmo idioma da descrição, sem acento, ligadas ao tema
  (gênero do livro, público, tipo de produto). Ex.: #romance #suspense #fone #gamer;
  em inglês #thriller #fantasy #selfhelp; em espanhol #novela #suspenso #autoayuda.
  Não repita as genéricas de e-book grátis, Kindle e Amazon, que já entram sozinhas.

Responda SÓ com um JSON válido, uma lista na mesma ordem: [{{"asin": "...", "descricao": "...", "titulo_curto": "...", "tags": ["#...", "..."]}}]

Itens:
{itens}"""


# ---------------- IA ----------------
def _montar_pedido(itens):
    resumo = []
    for i in itens:
        texto = i.get("descricao") or i.get("sobre") or ""
        resumo.append({
            "asin": i["asin"],
            "tipo": i.get("tipo", "livro"),
            "titulo": i.get("titulo") or i.get("titulo_completo", ""),
            "idioma": i.get("idioma") or "português",
            "texto": texto[:900],
        })
    return INSTRUCOES.format(itens=json.dumps(resumo, ensure_ascii=False, indent=1))


def _ler_json(texto):
    inicio, fim = texto.find("["), texto.rfind("]")
    return json.loads(texto[inicio: fim + 1])


def _via_api(pedido):
    import anthropic

    client = anthropic.Anthropic()
    resposta = client.beta.messages.create(
        model="claude-opus-5-5",
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": pedido}],
    )
    if resposta.stop_reason == "refusal":
        return None
    return "".join(b.text for b in resposta.content if b.type == "text")


# IA grátis do Google (Gemini), com a chave grátis do Google AI Studio (sem cartão),
# guardada no segredo GEMINI_API_KEY do GitHub. O GitHub Models (a grátis antiga) foi
# desligado pelo GitHub em 30/07/2026. Se um modelo estourar o limite do dia, passa para o próximo.
MODELOS_GRATIS = ("gemini-flash-latest", "gemini-3.8-flash", "gemini-flash-lite-latest")
URL_GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"


def _via_gratis(pedido):
    chave = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_KEY")
    if not chave:
        print("[escritor] IA grátis: falta o segredo GEMINI_API_KEY no GitHub.")
        return None
    corpo = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": pedido}]}],
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 4000},
    }).encode()
    for modelo in MODELOS_GRATIS:
        req = urllib.request.Request(
            URL_GEMINI.format(modelo=modelo), method="POST", data=corpo,
            headers={"x-goog-api-key": chave, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                dados = json.loads(r.read())
            partes = (dados.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
            texto = "".join(p.get("text", "") for p in partes if not p.get("thought"))
            if texto.strip():
                print(f"[escritor] IA grátis: {modelo}")
                return texto
            print(f"[escritor] IA grátis {modelo} não devolveu texto: {str(dados)[:200]}")
        except urllib.error.HTTPError as e:
            print(f"[escritor] IA grátis {modelo} recusou ({e.code}): {e.read()[:200]!r}")
        except Exception as e:
            print(f"[escritor] IA grátis {modelo} falhou ({type(e).__name__}: {e})")
    return None


def so_gratis():
    """Ajuste do painel: "Usar só a IA grátis" (não gasta crédito do Claude)."""
    try:
        import postador
        return bool(postador.estado().get("ia_gratis"))
    except Exception:
        return False


def _ordem():
    """Quem tenta escrever, em ordem. O primeiro que responder fica."""
    ordem = []
    if os.environ.get("ANTHROPIC_API_KEY") and not so_gratis():
        ordem.append(("Claude", _via_api))
    return ordem + [("IA grátis", _via_gratis), ("Claude Code", _via_claude_code)]


def responder(pedido):
    """Texto da primeira IA que responder (ou None)."""
    for nome, funcao in _ordem():
        try:
            texto = funcao(pedido)
            if texto and texto.strip():
                print(f"[escritor] escrito por: {nome}")
                return texto
        except Exception as e:
            print(f"[escritor] {nome} falhou ({type(e).__name__}: {e})")
    return None


def _via_claude_code(pedido):
    exe = shutil.which("claude")
    if not exe:
        return None
    r = subprocess.run(
        [exe, "-p", "--model", "sonnet", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'],
        input=pedido, capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    return r.stdout if r.returncode == 0 else None


def escrever(itens):
    """Preenche 'texto_post', 'titulo_curto' e 'tags' em cada item (em lote, 1 chamada)."""
    if not itens:
        return
    pedido = _montar_pedido(itens)
    resposta = None
    for nome, funcao in _ordem():
        try:
            bruto = funcao(pedido)
            if bruto:
                resposta = {r["asin"]: r for r in _ler_json(bruto)}
                print(f"[escritor] textos escritos pelo {nome}.")
                break
        except Exception as e:
            print(f"[escritor] {nome} falhou ({type(e).__name__}: {e})")
    for i in itens:
        r = (resposta or {}).get(i["asin"])
        if r and r.get("descricao"):
            i["texto_post"] = r["descricao"].replace("—", ",")
            i["titulo_curto"] = r.get("titulo_curto") or ""
            i["tags"] = [t if t.startswith("#") else "#" + t for t in r.get("tags", [])][:6]
        else:
            i["texto_post"] = _resumo_simples(i.get("descricao") or i.get("sobre") or "")
            i["titulo_curto"] = ""
            i["tags"] = []


def _resumo_simples(texto):
    frases = re.split(r"(?<=[.!?])\s+", " ".join(texto.split()))
    saida = ""
    for f in frases:
        if len(saida) + len(f) > 220:
            break
        saida += f + " "
    return saida.strip() or (texto[:217] + "..." if texto else "")


# ---------------- legendas ----------------
def _reais(valor):
    return f"R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _milhar(n):
    return f"{n:,}".replace(",", ".")


def _tags(item, extras):
    todas = []
    fixas = _lingua(item)["fixas"] if item.get("tipo") != "oferta" else ["#amazon"]
    for t in list(item.get("tags", [])) + extras + fixas:
        t = re.sub(r"[^\w#]", "", t.lower())
        if len(t) > 1 and t not in todas:
            todas.append(t)
    return " ".join(todas[:10])


# Tudo o que o post de livro escreve, em cada idioma. Livro de fora sai 100% no idioma dele
# (texto, preço, aviso do Kindle Unlimited, botão e hashtags), para o canal crescer fora do Brasil.
LINGUAS = {
    "português": {
        "selo": "🇧🇷 Português", "paginas": "páginas", "decimal": ",",
        "por": "💰 Por <b>{p}</b> no Kindle", "de_por": "💰 De <s>{a}</s> por <b>{z}</b>",
        "ku": "Grátis para quem assina o {ku}", "ver": "VER NA AMAZON", "gratis": "GRÁTIS POR TEMPO LIMITADO",
        "botao_gratis": "📲 BAIXAR GRÁTIS NA AMAZON", "botao_pago": "📲 VER O LIVRO NA AMAZON",
        "fixas": CONFIG["tags_fixas"], "extras": ["#ebook", "#leitura"],
    },
    "português de portugal": {
        "selo": "🇵🇹 Português de Portugal", "paginas": "páginas", "decimal": ",",
        "por": "💰 Por <b>{p}</b> no Kindle", "de_por": "💰 De <s>{a}</s> por <b>{z}</b>",
        "ku": "Grátis para assinantes do {ku}", "ver": "VER NA AMAZON", "gratis": "GRÁTIS POR TEMPO LIMITADO",
        "botao_gratis": "📲 DESCARREGAR GRÁTIS NA AMAZON", "botao_pago": "📲 VER O LIVRO NA AMAZON",
        "fixas": ["#ebookgratis", "#kindle", "#livrosgratuitos", "#amazon"],
        "extras": ["#ebook", "#leitura", "#portugal", "#livrosportugueses"],
    },
    "inglês": {
        "selo": "🇺🇸 English", "paginas": "pages", "decimal": ".",
        "por": "💰 Now <b>{p}</b> on Kindle", "de_por": "💰 Was <s>{a}</s>, now <b>{z}</b>",
        "ku": "Free with {ku}", "ver": "SEE IT ON AMAZON", "gratis": "FREE FOR A LIMITED TIME",
        "botao_gratis": "📲 GET IT FREE ON AMAZON", "botao_pago": "📲 SEE THE BOOK ON AMAZON",
        "fixas": ["#freekindlebooks", "#kindle", "#freeebooks", "#amazon"],
        "extras": ["#ebook", "#reading", "#englishbooks", "#booklovers"],
    },
    "espanhol": {
        "selo": "🇪🇸 Español", "paginas": "páginas", "decimal": ",",
        "por": "💰 Ahora <b>{p}</b> en Kindle", "de_por": "💰 Antes <s>{a}</s>, ahora <b>{z}</b>",
        "ku": "Gratis con {ku}", "ver": "VER EN AMAZON", "gratis": "GRATIS POR TIEMPO LIMITADO",
        "botao_gratis": "📲 DESCÁRGALO GRATIS EN AMAZON", "botao_pago": "📲 VER EL LIBRO EN AMAZON",
        "fixas": ["#librosgratis", "#kindle", "#ebookgratis", "#amazon"],
        "extras": ["#ebook", "#lectura", "#librosenespanol", "#leer"],
    },
}
PALAVRAS_GRATIS = ("gratis", "free", "gratuit")  # livro pago não leva hashtag de grátis


def _lingua(item):
    return LINGUAS.get(item.get("idioma") or "português", LINGUAS["português"])


def _preco(valor, lingua):
    texto = _reais(valor)
    return texto.replace(".", "X").replace(",", ".").replace("X", ",") if lingua["decimal"] == "." else texto


def estrangeiro(item):
    """Livro em outro idioma (não sai com as tags em português do canal)."""
    idioma = item.get("idioma") or "português"  # post sem idioma (manual, artigo) é português
    return item.get("tipo") != "oferta" and idioma in LINGUAS and idioma != "português"


def legenda_livro(l):
    e = html.escape
    t = _lingua(l)
    linhas = [f"📖 <b>{e(l['titulo'])}</b>"]
    if l.get("autor"):
        linhas.append(f"✍️ {e(l['autor'])}")
    if l.get("texto_post"):
        linhas += ["", e(l["texto_post"])]
    info = []
    if l.get("idioma") in LINGUAS:
        info.append(t["selo"])
    if l.get("paginas"):
        n = _milhar(l["paginas"])
        info.append(f"📄 {n.replace('.', ',') if t['decimal'] == '.' else n} {t['paginas']}")
    if info:
        linhas += ["", " · ".join(info)]
    linhas.append("")
    pago = (l.get("preco") or 0) > 0  # saiu da promoção grátis: mostra o preço de agora
    if pago:
        if l.get("best_seller") and (l.get("idioma") or "").startswith("portugu"):
            linhas.append("🏆 <b>Entre os mais vendidos da Loja Kindle</b>")  # a posição muda; o fato não
        linhas.append(t["por"].format(p=_preco(l["preco"], t)))
        if l.get("kindle_unlimited"):
            ku = CONFIG.get("link_kindle_unlimited")  # link de afiliado do Manoel para o KU
            nome = f'<a href="{e(ku, quote=True)}">Kindle Unlimited</a>' if ku else "Kindle Unlimited"
            linhas.append(f"📚 <b>{t['ku'].format(ku=nome)}</b>")
        if l.get("link"):
            linhas.append(f'👉 <a href="{e(l["link"], quote=True)}"><b>{t["ver"]}</b></a>')
    elif l.get("preco_sugerido"):
        linhas.append(t["de_por"].format(a=_preco(l["preco_sugerido"], t), z=_preco(0, t)))
    if pago:
        pass
    elif l.get("link"):  # o texto vira link (com a tag de afiliado)
        linhas.append(f'🕐 <a href="{e(l["link"], quote=True)}"><b>{t["gratis"]}</b></a> 🔥')
    else:
        linhas.append(f"🕐 <b>{t['gratis']}</b> 🔥")
    tags = _tags(l, t["extras"])
    if pago:
        tags = " ".join(x for x in tags.split() if not any(g in x for g in PALAVRAS_GRATIS))
    linhas += ["", f"📚: {CONFIG['canal_assinatura']}", "", tags]
    return _cortar("\n".join(linhas), l, legenda_livro)


def legenda_oferta(o):
    e = html.escape
    titulo = o.get("titulo_curto") or re.split(r"[,|–-]", o.get("titulo_completo", ""))[0][:60]
    linhas = ["🛒 <b>ACHADO NA AMAZON</b>", "", f"<b>{e(titulo.strip())}</b>"]
    if o.get("texto_post"):
        linhas += ["", e(o["texto_post"])]
    linhas.append("")
    if o.get("avaliacoes"):
        linhas.append(f"⭐ {str(o['nota']).replace('.', ',')} · {_milhar(o['avaliacoes'])} avaliações")
    if o.get("preco_antigo") and o.get("desconto"):
        linhas.append(f"💰 De <s>{_reais(o['preco_antigo'])}</s> por <b>{_reais(o['preco'])}</b> (-{o['desconto']}%)")
    elif o.get("preco"):
        linhas.append(f"💰 Por <b>{_reais(o['preco'])}</b>")
    linhas.append("⚡ <b>OFERTA POR TEMPO LIMITADO</b>")
    linhas.append(f"<i>Preço conferido em {o.get('conferido_em', '')}. Pode mudar a qualquer momento.</i>")
    linhas += ["", f"📚: {CONFIG['canal_assinatura']}", "", _tags(o, ["#oferta", "#promocao", "#achadinhos"])]
    return "\n".join(linhas)


FORMATOS = {
    "dica": "uma dica útil e prática, com um gancho forte na primeira linha",
    "promocao": "divulgação de uma promoção ou produto, com benefício claro e chamada para ação",
    "novidade": "uma novidade ou notícia do nicho, curta e clara",
    "lista": "uma lista numerada de 3 a 5 indicações, cada uma com o motivo em poucas palavras",
    "pergunta": "uma pergunta para engajar o público a responder nos comentários",
    "aviso": "um aviso ou recado do canal para os seguidores",
}

PEDIDO_LIVRE = """Escreva UM post para um canal de Telegram em português do Brasil.
Nicho do canal: {nicho}
Formato: {formato}
O que o post precisa dizer: {tema}

Regras:
- No máximo 700 caracteres. Frases curtas, linhas curtas, fácil de ler no celular.
- Emojis com moderação, de preferência no começo das linhas.
- Para destacar, use **assim** (negrito). Não use outros símbolos de formatação.
- Não use travessão.
- Não invente preço, número, data, link, cupom ou fato que não esteja no pedido. Se faltar, escreva sem.
- Termine com 3 a 5 hashtags do nicho, sem acento.
Responda só com o texto do post, sem explicação."""


def post_livre(tema, formato="dica", nicho=""):
    """Escreve um post de qualquer nicho. Devolve o texto (com **negrito**) ou None."""
    pedido = PEDIDO_LIVRE.format(nicho=nicho or "geral", formato=FORMATOS.get(formato, FORMATOS["dica"]),
                                 tema=tema.strip())
    texto = (responder(pedido) or "").strip()
    return texto.replace("—", ",").replace("–", ",") if texto else None


def _cortar(texto, item, refazer):
    """Foto no Telegram aceita até 1024 caracteres. Se passar, encurta a descrição."""
    if len(texto) <= 1024 or not item.get("texto_post"):
        return texto
    item["texto_post"] = item["texto_post"][: max(0, len(item["texto_post"]) - (len(texto) - 1021))] + "..."
    return refazer(item)


def legenda(item):
    return legenda_oferta(item) if item.get("tipo") == "oferta" else legenda_livro(item)


def botao(item):
    if item.get("tipo") == "oferta":
        texto = "🛒 VER OFERTA NA AMAZON"
    elif (item.get("preco") or 0) > 0:
        texto = _lingua(item)["botao_pago"]
    else:
        texto = _lingua(item)["botao_gratis"]
    return [{"text": texto, "url": item["link"]}]


if __name__ == "__main__":  # teste rápido: python escritor.py
    exemplo = {"asin": "X", "tipo": "livro", "titulo": "Teste", "autor": "Autor", "paginas": 200,
               "idioma": "português", "preco_sugerido": 3, "link": "https://amazon.com.br",
               "descricao": "Uma história de teste. Muito boa.", "tags": ["#romance"]}
    exemplo["texto_post"] = _resumo_simples(exemplo["descricao"])
    print(legenda(exemplo))
