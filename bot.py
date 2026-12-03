"""
Bot de ofertas para grupos de WhatsApp (modelo semiautomático).

Todo dia ele:
  1. pega as ofertas de cada nicho (API da Shopee, se configurada, ou a planilha);
  2. escolhe as melhores que ainda não foram postadas;
  3. monta as mensagens prontas e gera a página docs/index.html,
     com um botão "Enviar no WhatsApp" para cada oferta.

Só usa bibliotecas que já vêm com o Python (não precisa instalar nada).
"""

import csv
import datetime
import hashlib
import html
import io
import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
ARQ_CONFIG = BASE / "config.json"
ARQ_ESTADO = BASE / "estado.json"
ARQ_PAGINA = BASE / "docs" / "index.html"
FUSO_BR = datetime.timezone(datetime.timedelta(hours=-3))
DIAS_SEM_REPETIR = 30  # um produto não volta antes disso
SHOPEE_URL = "https://open-api.affiliate.shopee.com.br/graphql"


# ---------------------------------------------------------------- utilidades

def hoje() -> str:
    return datetime.datetime.now(FUSO_BR).date().isoformat()


def reais(valor) -> str:
    try:
        v = float(str(valor).replace("R$", "").replace(",", ".").strip())
    except ValueError:
        return str(valor)
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def numero(valor, padrao=0.0) -> float:
    try:
        return float(str(valor).replace(",", ".").strip())
    except (TypeError, ValueError):
        return padrao


def baixar_texto(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "bot-ofertas/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8-sig")


def carregar_estado() -> dict:
    if ARQ_ESTADO.exists():
        return json.loads(ARQ_ESTADO.read_text(encoding="utf-8"))
    return {"postados": {}, "dia": None, "selecao": {}}


def salvar_estado(estado: dict) -> None:
    ARQ_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- fontes

def ofertas_da_planilha(nicho: dict) -> list:
    origem = nicho.get("planilha", "").strip()
    if not origem:
        return []
    texto = baixar_texto(origem) if origem.startswith("http") else (BASE / origem).read_text(encoding="utf-8-sig")
    ofertas = []
    for linha in csv.DictReader(io.StringIO(texto)):
        linha = {(k or "").strip().lower(): (v or "").strip() for k, v in linha.items()}
        if not linha.get("link") or not linha.get("titulo"):
            continue
        preco, antigo = numero(linha.get("preco")), numero(linha.get("preco_antigo"))
        desconto = round((1 - preco / antigo) * 100) if antigo > preco > 0 else 0
        ofertas.append({
            "id": linha["link"],
            "titulo": linha["titulo"],
            "preco": linha.get("preco", ""),
            "preco_antigo": linha.get("preco_antigo", ""),
            "desconto": desconto,
            "cupom": linha.get("cupom", ""),
            "observacao": linha.get("observacao", ""),
            "link": linha["link"],
            "imagem": "",
            "avaliacao": None,
            "vendidos": None,
        })
    return ofertas  # a ordem da planilha é respeitada


def shopee_configurada() -> bool:
    return bool(os.environ.get("SHOPEE_APP_ID") and os.environ.get("SHOPEE_SECRET"))


def shopee_consulta(query: str) -> dict:
    app_id, segredo = os.environ["SHOPEE_APP_ID"], os.environ["SHOPEE_SECRET"]
    corpo = json.dumps({"query": query}, separators=(",", ":"))
    ts = str(int(time.time()))
    assinatura = hashlib.sha256((app_id + ts + corpo + segredo).encode()).hexdigest()
    req = urllib.request.Request(
        SHOPEE_URL,
        data=corpo.encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"SHA256 Credential={app_id}, Timestamp={ts}, Signature={assinatura}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        resposta = json.loads(r.read().decode())
    if resposta.get("errors"):
        raise RuntimeError(f"Erro da API Shopee: {resposta['errors']}")
    return resposta["data"]


def ofertas_da_shopee(nicho: dict) -> list:
    regras = nicho.get("shopee", {})
    vistos, ofertas = set(), []
    for palavra in regras.get("palavras_chave", []):
        query = (
            "{ productOfferV2(keyword: %s, sortType: 2, page: 1, limit: 30) {"
            " nodes { itemId productName priceMin priceDiscountRate commissionRate"
            " ratingStar sales imageUrl offerLink } } }" % json.dumps(palavra, ensure_ascii=False)
        )
        try:
            nos = shopee_consulta(query)["productOfferV2"]["nodes"]
        except Exception as erro:  # uma palavra com erro não derruba as outras
            print(f"  ! falha ao buscar '{palavra}': {erro}")
            continue
        for n in nos:
            item = str(n.get("itemId"))
            if item in vistos:
                continue
            vistos.add(item)
            avaliacao = numero(n.get("ratingStar"))
            desconto = int(numero(n.get("priceDiscountRate")))
            vendidos = int(numero(n.get("sales")))
            if avaliacao < regras.get("avaliacao_minima", 0):
                continue
            if desconto < regras.get("desconto_minimo", 0):
                continue
            if vendidos < regras.get("vendas_minimas", 0):
                continue
            ofertas.append({
                "id": item,
                "titulo": n.get("productName", "").strip(),
                "preco": n.get("priceMin", ""),
                "preco_antigo": "",
                "desconto": desconto,
                "cupom": "",
                "observacao": "",
                "link": n.get("offerLink", ""),
                "imagem": n.get("imageUrl", ""),
                "avaliacao": avaliacao,
                "vendidos": vendidos,
                "_nota": desconto * 2 + min(vendidos, 5000) / 100 + numero(n.get("commissionRate")) * 100,
            })
    ofertas.sort(key=lambda o: o["_nota"], reverse=True)
    return ofertas


# ---------------------------------------------------------------- seleção

def escolher(nicho: dict, ofertas: list, estado: dict) -> list:
    postados = estado["postados"].setdefault(nicho["id"], {})
    limite = (datetime.date.fromisoformat(hoje()) - datetime.timedelta(days=DIAS_SEM_REPETIR)).isoformat()
    for chave in [k for k, dia in postados.items() if dia < limite]:
        del postados[chave]  # liberado para voltar depois de 30 dias
    novas = [o for o in ofertas if o["id"] not in postados and o["link"]]
    escolhidas = novas[: int(nicho.get("ofertas_por_dia", 4))]
    for o in escolhidas:
        postados[o["id"]] = hoje()
        o.pop("_nota", None)
    return escolhidas


# ---------------------------------------------------------------- mensagem e página

def montar_mensagem(o: dict, nicho: dict) -> str:
    linhas = [f"{nicho.get('emoji', '🔥')} *{o['titulo']}*", ""]
    if o.get("preco_antigo"):
        linhas.append(f"De ~{reais(o['preco_antigo'])}~ por *{reais(o['preco'])}*")
    else:
        linhas.append(f"Por *{reais(o['preco'])}*" + (f" ({o['desconto']}% OFF)" if o.get("desconto") else ""))
    if o.get("preco_antigo") and o.get("desconto"):
        linhas[-1] += f" ({o['desconto']}% OFF)"
    extras = []
    if o.get("avaliacao"):
        extras.append(f"⭐ {str(o['avaliacao']).replace('.', ',')}")
    if o.get("vendidos"):
        extras.append(f"{o['vendidos']}+ vendidos")
    if extras:
        linhas.append(" | ".join(extras))
    if o.get("observacao"):
        linhas.append(f"✅ {o['observacao']}")
    if o.get("cupom"):
        linhas.append(f"🎟️ Cupom: *{o['cupom']}*")
    linhas += ["", f"🛒 {o['link']}"]
    if nicho.get("rodape"):
        linhas += ["", f"_{nicho['rodape']}_"]
    return "\n".join(linhas)


def gerar_pagina(selecao: dict, nichos: dict, avisos: list) -> str:
    dia_br = datetime.date.fromisoformat(hoje()).strftime("%d/%m/%Y")
    blocos = []
    for nid, ofertas in selecao.items():
        nicho = nichos[nid]
        cartoes = []
        for i, o in enumerate(ofertas):
            msg = montar_mensagem(o, nicho)
            chave = f"{hoje()}-{nid}-{i}"
            img = f'<img src="{html.escape(o["imagem"])}" alt="">' if o.get("imagem") else ""
            cartoes.append(f"""
      <div class="card" id="{chave}">
        {img}
        <pre>{html.escape(msg)}</pre>
        <div class="acoes">
          <a class="zap" href="https://wa.me/?text={urllib.parse.quote(msg)}" onclick="marcar('{chave}')">Enviar no WhatsApp</a>
          <button onclick="copiar(this, '{chave}')">Copiar</button>
        </div>
        <textarea hidden>{html.escape(msg)}</textarea>
      </div>""")
        if not cartoes:
            cartoes.append('<p class="vazio">Sem ofertas novas hoje. Adicione mais linhas na planilha.</p>')
        blocos.append(f"<h2>{html.escape(nicho.get('emoji', ''))} {html.escape(nicho['nome'])}</h2>{''.join(cartoes)}")
    avisos_html = "".join(f'<p class="aviso">{html.escape(a)}</p>' for a in avisos)
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Ofertas do dia</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#f3f4f6; margin:0; padding:16px; color:#111; }}
  h1 {{ font-size:1.3rem; margin:0 0 4px; }}
  .sub {{ color:#555; margin:0 0 16px; font-size:.9rem; }}
  h2 {{ font-size:1.1rem; margin:24px 0 8px; }}
  .card {{ background:#fff; border-radius:12px; padding:14px; margin-bottom:12px; box-shadow:0 1px 3px #0002; }}
  .card img {{ width:100%; max-height:220px; object-fit:contain; border-radius:8px; }}
  .card.feito {{ opacity:.45; }}
  .card.feito .zap::after {{ content:" ✓"; }}
  pre {{ white-space:pre-wrap; font-family:inherit; font-size:.95rem; margin:8px 0 12px; }}
  .acoes {{ display:flex; gap:8px; }}
  .zap {{ flex:1; text-align:center; background:#25d366; color:#fff; padding:12px; border-radius:10px; text-decoration:none; font-weight:600; }}
  button {{ border:1px solid #ccc; background:#fff; border-radius:10px; padding:12px 14px; font-size:.95rem; }}
  .aviso {{ background:#fff3cd; padding:10px; border-radius:8px; }}
  .vazio {{ color:#777; }}
</style>
</head>
<body>
<h1>Ofertas do dia</h1>
<p class="sub">{dia_br} · toque em "Enviar no WhatsApp" e escolha o grupo</p>
{avisos_html}
{''.join(blocos)}
<script>
  function salvar(k) {{ try {{ localStorage.setItem(k, "1"); }} catch (e) {{}} }}
  function marcar(k) {{ salvar(k); document.getElementById(k).classList.add("feito"); }}
  function copiar(botao, k) {{
    const texto = document.getElementById(k).querySelector("textarea").value;
    navigator.clipboard.writeText(texto).then(() => {{ botao.textContent = "Copiado!"; marcar(k); }});
  }}
  document.querySelectorAll(".card").forEach(c => {{
    try {{ if (localStorage.getItem(c.id)) c.classList.add("feito"); }} catch (e) {{}}
  }});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- principal

def main() -> None:
    config = json.loads(ARQ_CONFIG.read_text(encoding="utf-8"))
    nichos = {n["id"]: n for n in config["nichos"] if n.get("ativo", True)}
    estado = carregar_estado()
    avisos = []

    if estado.get("dia") != hoje():  # só sorteia uma vez por dia
        estado["dia"], estado["selecao"] = hoje(), {}
        for nid, nicho in nichos.items():
            print(f"Nicho: {nicho['nome']}")
            ofertas = []
            if shopee_configurada() and nicho.get("shopee"):
                ofertas = ofertas_da_shopee(nicho)
                print(f"  {len(ofertas)} ofertas da API Shopee")
            try:
                ofertas += ofertas_da_planilha(nicho)  # a planilha entra junto (ou sozinha, sem API)
            except Exception as erro:
                avisos.append(f"Não consegui ler a planilha de {nicho['nome']}: {erro}")
            estado["selecao"][nid] = escolher(nicho, ofertas, estado)
            print(f"  {len(estado['selecao'][nid])} escolhidas para hoje")
    else:
        print("As ofertas de hoje já foram escolhidas; só refazendo a página.")

    selecao = {nid: estado["selecao"].get(nid, []) for nid in nichos}
    ARQ_PAGINA.parent.mkdir(exist_ok=True)
    ARQ_PAGINA.write_text(gerar_pagina(selecao, nichos, avisos), encoding="utf-8")
    salvar_estado(estado)
    print(f"Página gerada em {ARQ_PAGINA}")


if __name__ == "__main__":
    main()
