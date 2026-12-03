"""Escolher em quais canais garimpar e postar agora. Usado pelo bot (Telegram) e pelo painel.

Chaves de postar: "c<id>" (canal de livros e ofertas), "cursos", "achadinhos", "ingles", "renda", "prompts".
Chaves de garimpar: "livros" (livros e ofertas na Amazon) e "prompts".
"""
import importlib
import os
import threading

import banco
import central
import postador

GARIMPOS = {"livros": "📚 Livros e ofertas", "prompts": "🍌 Prompts"}


def opcoes_postar():
    ops = {f"c{c['id']}": "📚 " + (c["nome"] or c["chat"]) for c in banco.canais(so_auto=True)}
    ops["cursos"] = "🎓 Cursos"
    ops["achadinhos"] = "🏠 Achadinhos"
    for n, d in central.NICHOS.items():
        ops[n] = f"{d['emoji']} {d['nome']}"
    return ops


def garimpar_prompts():
    """Na nuvem chama o robô do canal de prompts (prompts.yml); no PC roda aqui mesmo, em segundo plano."""
    if os.environ.get("GITHUB_ACTIONS"):
        import requests
        r = requests.post(
            f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/prompts.yml/dispatches",
            headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {"acao": "garimpar"}}, timeout=30)
        if r.status_code >= 300:
            raise RuntimeError(f"Não consegui começar o garimpo de prompts ({r.status_code}). Tente de novo.")
    else:
        import prompts

        def trabalho():
            try:
                prompts.garimpar()
            except Exception as x:
                postador.avisar(f"⚠️ O garimpo de prompts falhou: {x}")
        threading.Thread(target=trabalho, daemon=True).start()


def garimpar(chaves):
    """Começa os garimpos escolhidos. Devolve uma linha por garimpo."""
    linhas = []
    if "livros" in chaves:
        linhas.append("📚 Livros e ofertas: começou, leva uns 20 minutos." if postador.garimpar_em_segundo_plano()
                      else "📚 Livros e ofertas: já estava garimpando.")
    if "prompts" in chaves:
        try:
            garimpar_prompts()
            linhas.append("🍌 Prompts: começou, leva uns 5 minutos. As prévias chegam no seu privado.")
        except Exception as x:
            linhas.append(f"🍌 Prompts: {x}")
    return linhas or ["Nenhum garimpo escolhido."]


def postar(chaves):
    """Posta 1 post agora em cada canal escolhido. Devolve uma linha por canal (✅ ou ⚠️)."""
    ops, linhas = opcoes_postar(), []
    livros = [c for c in banco.canais(so_auto=True) if f"c{c['id']}" in chaves]
    if livros:
        nomes = ", ".join(ops[f"c{c['id']}"] for c in livros)
        try:
            ok = postador.postar_proximo(canais_lista=livros)
            linhas.append(f"{'✅' if ok else '⚠️'} {nomes}: {'postado' if ok else 'a fila acabou'}")
        except Exception as x:
            linhas.append(f"⚠️ {nomes}: {x}")
    for chave in ("cursos", "achadinhos"):
        if chave in chaves:
            try:
                ok = importlib.import_module(chave).postar_um()
                linhas.append(f"{'✅' if ok else '⚠️'} {ops[chave]}: {'postado' if ok else 'nada novo no site agora'}")
            except Exception as x:
                linhas.append(f"⚠️ {ops[chave]}: {x}")
    for n in central.NICHOS:
        if n in chaves:
            try:
                item, mid = central.postar(n)
                linhas.append(f"✅ {ops[n]}: postado" if mid else f"⚠️ {ops[n]}: a fila está vazia")
            except Exception as x:
                linhas.append(f"⚠️ {ops[n]}: {x}")
    return linhas or ["Nenhum canal escolhido."]
