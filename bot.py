"""
Bot de ofertas para grupos de WhatsApp (modelo semiautomático) — versão 2.

O que ele faz:
  1. lê a planilha (abas Ofertas, Banco e Cupons) e, se configurada, a API da Shopee;
  2. à noite (depois das 12h) prepara as ofertas do DIA SEGUINTE; de manhã, as do dia;
  3. escolhe de 10 a 12 ofertas por grupo (Nail, Achados...), em rodízio,
     colocando primeiro os produtos do Banco com alerta POSTAR;
  4. dá um horário sugerido para cada oferta e monta a mensagem fixa de cupons das 00:00;
  5. se a planilha mudar, refaz a seleção do dia na próxima vez que rodar;
  6. gera a página docs/index.html com botões "Copiar" e "Abrir no WhatsApp".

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
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
ARQ_CONFIG = BASE / "config.json"
ARQ_ESTADO = BASE / "estado.json"
ARQ_PAGINA = BASE / "docs" / "index.html"
FUSO_BR = datetime.timezone(datetime.timedelta(hours=-3))
SHOPEE_URL = "https://open-api.affiliate.shopee.com.br/graphql"
DIAS_SEMANA = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
PALAVRAS_INTERNAS = ("conferir", "inflado", "verificar", "checar", "interno")


# ---------------------------------------------------------------- utilidades

def agora() -> datetime.datetime:
    return datetime.datetime.now(FUSO_BR)


def sem_acento(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    return "".join(c for c in texto if not unicodedata.combining(c)).strip().lower()


def numero(valor, padrao=0.0) -> float:
    """Entende 32,90 / 32.90 / R$ 1.234,56 / 44%."""
    t = str(valor or "").replace("R$", "").replace("%", "").replace(" ", "").strip()
    if "," in t and "." in t:
        t = t.replace(".", "")
    t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return padrao


def reais(valor) -> str:
    v = numero(valor, None)
    if v is None:
        return str(valor)
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def data_br(texto: str):
    """'12/12/2026' -> date (ou None)."""
    try:
        d, m, a = [int(x) for x in str(texto).strip().split("/")]
        return datetime.date(a if a > 100 else 2000 + a, m, d)
    except (ValueError, TypeError):
        return None


def baixar_texto(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "bot-ofertas/2.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8-sig")


def ler_csv(texto: str) -> list:
    linhas = []
    for linha in csv.DictReader(io.StringIO(texto)):
        linhas.append({sem_acento(k): (v or "").strip() for k, v in linha.items() if k})
    return linhas


def eh_exemplo(*textos) -> bool:
    return any("exemplo" in sem_acento(t) for t in textos)


def carregar_estado() -> dict:
    estado = {}
    if ARQ_ESTADO.exists():
        try:
            estado = json.loads(ARQ_ESTADO.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            estado = {}
    if not isinstance(estado.get("postados"), dict) or "dias" not in estado:
        estado = {"postados": {}, "dias": {}}  # formato antigo: começa do zero
    return estado


def salvar_estado(estado: dict) -> None:
    ARQ_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- planilha

def url_aba(config: dict, aba: str) -> str:
    base = config.get("planilha_publicada", "").strip()
    gid = config.get("abas", {}).get(aba)
    if not base or gid in (None, ""):
        return ""
    return f"{base}?gid={gid}&single=true&output=csv"


def oferta(link, titulo, preco, preco_antigo="", cupom="", observacao="", loja="", grupo="", origem="planilha", destaque="", indica=""):
    p, a = numero(preco), numero(preco_antigo)
    desconto = round((1 - p / a) * 100) if a > p > 0 else 0
    if desconto > 75:  # desconto alto demais costuma ser preço "inflado"
        preco_antigo, desconto = "", 0
    return {
        "id": link, "link": link, "titulo": titulo, "preco": preco, "preco_antigo": preco_antigo,
        "desconto": desconto, "cupom": cupom, "observacao": observacao, "loja": loja,
        "grupo": grupo, "origem": origem, "destaque": destaque, "indica": indica, "imagem": "", "avaliacao": None, "vendidos": None,
    }


def ler_ofertas(config: dict) -> list:
    url = url_aba(config, "ofertas")
    if not url:
        return []
    saida = []
    for l in ler_csv(baixar_texto(url)):
        if not l.get("link") or not l.get("titulo") or eh_exemplo(l["titulo"], l["link"]):
            continue
        saida.append(oferta(l["link"], l["titulo"], l.get("preco", ""), l.get("preco_antigo", ""),
                            l.get("cupom", ""), l.get("observacao", ""), l.get("loja", ""), l.get("grupo", ""),
                            destaque=l.get("destaque", ""), indica=l.get("indica", "")))
    return saida


def ler_banco(config: dict) -> list:
    """Só os produtos do Banco com alerta POSTAR (e não reprovados)."""
    url = url_aba(config, "banco")
    if not url:
        return []
    saida = []
    for l in ler_csv(baixar_texto(url)):
        if sem_acento(l.get("alerta")) != "postar" or sem_acento(l.get("aprovado")) in ("nao", "n"):
            continue
        if not l.get("link") or not l.get("titulo") or eh_exemplo(l["titulo"], l["link"]):
            continue
        # a observação do Banco é anotação sua: não vai para a mensagem
        o = oferta(l["link"], l["titulo"], l.get("preco_atual", ""), l.get("preco_normal", ""), "",
                   "", l.get("loja", ""), l.get("grupo", ""), origem="banco", indica=l.get("indica", ""))
        saida.append(o)
    return saida


def ler_cupons(config: dict, dia: datetime.date) -> list:
    url = url_aba(config, "cupons")
    if not url:
        return []
    saida = []
    for l in ler_csv(baixar_texto(url)):
        if not (l.get("codigo") or l.get("observacao")) or eh_exemplo(l.get("codigo"), l.get("observacao")):
            continue
        if sem_acento(l.get("situacao")) == "vencido":
            continue
        validade = data_br(l.get("valido_ate"))
        if validade and validade < dia:
            continue
        l["_validade"] = validade
        saida.append(l)
    return saida


# ---------------------------------------------------------------- API Shopee (quando sair)

def shopee_configurada() -> bool:
    return bool(os.environ.get("SHOPEE_APP_ID") and os.environ.get("SHOPEE_SECRET"))


def shopee_consulta(query: str) -> dict:
    app_id, segredo = os.environ["SHOPEE_APP_ID"], os.environ["SHOPEE_SECRET"]
    corpo = json.dumps({"query": query}, separators=(",", ":"))
    ts = str(int(time.time()))
    assinatura = hashlib.sha256((app_id + ts + corpo + segredo).encode()).hexdigest()
    req = urllib.request.Request(
        SHOPEE_URL, data=corpo.encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"SHA256 Credential={app_id}, Timestamp={ts}, Signature={assinatura}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        resposta = json.loads(r.read().decode())
    if resposta.get("errors"):
        raise RuntimeError(f"Erro da API Shopee: {resposta['errors']}")
    return resposta["data"]


def ofertas_da_shopee(grupo: dict) -> list:
    regras = grupo.get("shopee", {})
    vistos, saida = set(), []
    for palavra in regras.get("palavras_chave", []):
        query = (
            "{ productOfferV2(keyword: %s, sortType: 2, page: 1, limit: 30) {"
            " nodes { itemId productName priceMin priceDiscountRate commissionRate"
            " ratingStar sales imageUrl offerLink } } }" % json.dumps(palavra, ensure_ascii=False)
        )
        try:
            nos = shopee_consulta(query)["productOfferV2"]["nodes"]
        except Exception as erro:
            print(f"  ! falha ao buscar '{palavra}': {erro}")
            continue
        for n in nos:
            item = str(n.get("itemId"))
            if item in vistos:
                continue
            vistos.add(item)
            avaliacao, vendidos = numero(n.get("ratingStar")), int(numero(n.get("sales")))
            if avaliacao < regras.get("avaliacao_minima", 0) or vendidos < regras.get("vendas_minimas", 0):
                continue
            o = oferta(n.get("offerLink", ""), n.get("productName", "").strip(), n.get("priceMin", ""),
                       loja="Shopee", grupo=grupo["id"], origem="api")
            o.update({"imagem": n.get("imageUrl", ""), "avaliacao": avaliacao, "vendidos": vendidos})
            saida.append(o)
    saida.sort(key=lambda o: (o["vendidos"] or 0), reverse=True)  # mais vendidos primeiro
    return saida


# ---------------------------------------------------------------- seleção

def dia_alvo(config: dict) -> datetime.date:
    """Depois do horário de virada (12h), prepara o dia seguinte."""
    virada = int(config.get("preparar_amanha_a_partir_das", 12))
    a = agora()
    return a.date() + datetime.timedelta(days=1) if a.hour >= virada else a.date()


def quantidade_do_dia(config: dict, grupo: dict, dia: datetime.date) -> int:
    especiais = config.get("dias_especiais", {})
    return int(especiais.get(dia.isoformat(), grupo.get("ofertas_por_dia", 12)))


def horarios(config: dict, n: int) -> list:
    """Espalha n horários entre o início e o fim do dia (de 5 em 5 minutos)."""
    def minutos(h):
        hh, mm = h.split(":")
        return int(hh) * 60 + int(mm)
    ini, fim = minutos(config.get("horario_inicio", "08:00")), minutos(config.get("horario_fim", "22:00"))
    if n <= 1:
        return [f"{ini // 60:02d}:{ini % 60:02d}"][:n]
    passo = (fim - ini) / (n - 1)
    saida = []
    for i in range(n):
        m = int(round((ini + passo * i) / 5) * 5)
        saida.append(f"{m // 60:02d}:{m % 60:02d}")
    return saida


def escolher(candidatas: list, postados: dict, dia: datetime.date, n: int, folga: int) -> list:
    """Rodízio: Banco (POSTAR) primeiro; depois as nunca postadas, na ordem da planilha;
    depois as postadas há mais tempo. Pula o que saiu nos últimos `folga` dias."""
    limite = (dia - datetime.timedelta(days=folga)).isoformat()
    hoje_iso = dia.isoformat()
    vistos, livres, recentes = set(), [], []
    for pos, o in enumerate(candidatas):
        if not o["link"] or o["id"] in vistos:
            continue
        vistos.add(o["id"])
        ultimo = postados.get(o["id"])
        if ultimo and ultimo >= hoje_iso:
            ultimo = ""  # marca de uma seleção antiga deste mesmo dia
        prioridade = 0 if o["origem"] == "banco" else 1
        item = (prioridade, ultimo or "", pos, o)
        (recentes if ultimo and ultimo >= limite else livres).append(item)
    livres.sort(key=lambda t: (t[0], t[1], t[2]))
    recentes.sort(key=lambda t: (t[1], t[2]))  # se faltar, completa com as que saíram há mais tempo
    return [t[3] for t in (livres + recentes)[:n]]


def assinatura(dados) -> str:
    return hashlib.sha256(json.dumps(dados, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- mensagens

def observacao_publica(obs: str) -> str:
    partes = [p.strip() for p in str(obs or "").split(";")]
    return "; ".join(p for p in partes if p and not any(w in sem_acento(p) for w in PALAVRAS_INTERNAS))


def montar_mensagem(o: dict, grupo: dict, config: dict) -> str:
    """Modelo:
        💅 *Título*

        💰 De ~R$ 43,56~ por *R$ 16,99*
        📉 61% OFF
        ✨ destaque (coluna opcional)

        💖 frase de indicação (coluna indica: Sim = frase padrão do grupo; ou escreva a frase)

        👉 *Compre aqui:* link do produto

        🎟️ Cupom: *CODIGO* (só quando a coluna cupom estiver preenchida)
        Insira o código aqui antes de pagar: link de resgate

        _⚠️ rodapé_
    O link do produto vem ANTES do link de resgate porque o WhatsApp
    mostra a foto do primeiro link da mensagem."""
    topo = f"{grupo.get('emoji', '🔥')} *{o['titulo']}*"
    if o["origem"] == "banco":
        topo = "🚨 *BAIXOU O PREÇO!*\n" + topo
    linhas = [topo, ""]
    if o.get("preco"):
        if o.get("preco_antigo"):
            linhas.append(f"💰 De ~{reais(o['preco_antigo'])}~ por *{reais(o['preco'])}*")
        else:
            linhas.append(f"💰 Por *{reais(o['preco'])}*")
    if o.get("desconto"):
        linhas.append(f"📉 {o['desconto']}% OFF")
    if o.get("destaque"):
        linhas.append(f"✨ {o['destaque']}")
    indica = (o.get("indica") or "").strip()
    if indica and sem_acento(indica) not in ("nao", "n", "-"):
        padrao = grupo.get("frase_indica", "💖 *Usamos e indicamos!*")
        linhas += ["", padrao if sem_acento(indica) in ("sim", "s", "x") else f"💖 {indica}"]
    linhas += ["", f"👉 *Compre aqui:* {o['link']}"]
    if o.get("cupom"):
        linhas += ["", f"🎟️ Cupom: *{o['cupom']}*"]
        if config.get("link_resgatar_codigo"):
            linhas.append(f"Insira o código aqui antes de pagar: {config['link_resgatar_codigo']}")
    rodape = grupo.get("rodape", config.get("rodape", ""))
    if rodape:
        linhas += ["", f"_{rodape}_"]
    return "\n".join(linhas)


def mensagem_cupons(config: dict, cupons: list, dia: datetime.date) -> str:
    linhas = [f"🎟️ *CUPONS DO DIA — {dia.strftime('%d/%m')}*", ""]
    if config.get("link_cupons"):
        linhas += ["👉 Resgate os cupons da Shopee *antes* de comprar:", config["link_cupons"], ""]
    cupons = [c for c in cupons if c.get("codigo")]
    if cupons:
        linhas.append("🔑 *Cupons com código*")
        if config.get("link_resgatar_codigo"):
            linhas += ["Insira o código aqui:", config["link_resgatar_codigo"]]
        for c in cupons:
            partes = [f"*{c['codigo']}*"]
            if c.get("desconto"):
                partes.append(c["desconto"])
            if numero(c.get("compra_minima")):
                partes.append(f"acima de {reais(c['compra_minima'])}")
            if c.get("loja"):
                partes.append(f"({c['loja']}{' · ' + c['categoria'] if c.get('categoria') else ''})")
            if c.get("_validade"):
                partes.append(f"até {c['_validade'].strftime('%d/%m')}")
            linha = "• " + " ".join(p for p in partes if p)
            if c.get("observacao"):
                linha += f" — {c['observacao']}"
            linhas.append(linha)
        linhas.append("")
    linhas.append("_Os cupons acabam rápido: resgate logo cedo!_")
    return "\n".join(linhas)


# ---------------------------------------------------------------- página

def cartao(chave: str, msg: str, hora: str, alerta: str = "", destaque: bool = False) -> str:
    alerta_html = f'<p class="alerta">⚠️ {html.escape(alerta)}</p>' if alerta else ""
    return f"""
      <div class="card{' fixo' if destaque else ''}" id="{chave}">
        <div class="hora">⏰ Agendar para <b>{hora}</b></div>
        {alerta_html}
        <pre>{html.escape(msg)}</pre>
        <div class="acoes">
          <button class="principal" onclick="copiar(this, '{chave}')">Copiar</button>
          <a class="zap" href="https://wa.me/?text={urllib.parse.quote(msg)}" onclick="marcar('{chave}')">Abrir no WhatsApp</a>
        </div>
        <textarea hidden>{html.escape(msg)}</textarea>
      </div>"""


def gerar_pagina(dia: datetime.date, secoes: list, avisos: list, config: dict) -> str:
    titulo_dia = f"{DIAS_SEMANA[dia.weekday()]}, {dia.strftime('%d/%m/%Y')}"
    gerado = agora().strftime("%d/%m às %H:%M")
    blocos = []
    for s in secoes:
        g = s["grupo"]
        cartoes = [cartao(f"{dia}-{g['id']}-cupons", s["msg_cupons"], "00:00", destaque=True)]
        for i, (hora, o) in enumerate(s["itens"]):
            alerta = "conferir o link antes de postar" if "conferir" in sem_acento(o.get("observacao")) else ""
            cartoes.append(cartao(f"{dia}-{g['id']}-{i}", montar_mensagem(o, g, s["config"]), hora, alerta))
        falta = s["pedidas"] - len(s["itens"])
        extra = f'<p class="vazio">Faltaram {falta} ofertas: cadastre mais produtos deste grupo na planilha.</p>' if falta > 0 else ""
        blocos.append(f"<h2>{html.escape(g.get('emoji', ''))} {html.escape(g['nome'])} "
                      f"<small>({len(s['itens'])} ofertas)</small></h2>{''.join(cartoes)}{extra}")
    avisos_html = "".join(f'<p class="aviso">{html.escape(a)}</p>' for a in avisos)
    links_js = json.dumps({"cupons": config.get("link_cupons", ""), "codigo": config.get("link_resgatar_codigo", "")})
    relampago = """
<details class="card relampago">
  <summary>⚡ Saiu um cupom agora? Monte a mensagem aqui</summary>
  <label>Código (deixe vazio se for só resgatar na página)<input id="rc_codigo" placeholder="EX: BELEZA15"></label>
  <label>Desconto<input id="rc_desc" placeholder="EX: R$ 20 off ou 15% off"></label>
  <label>Compra mínima<input id="rc_min" placeholder="EX: 49,00"></label>
  <label>Vale até<input id="rc_ate" placeholder="EX: hoje às 23h59 ou acabar"></label>
  <label>Observação<input id="rc_obs" placeholder="EX: só para itens de beleza"></label>
  <button class="principal" onclick="montarCupom()">Montar mensagem</button>
  <pre id="rc_msg"></pre>
  <div class="acoes" id="rc_acoes" hidden>
    <button class="principal" onclick="copiarCupom(this)">Copiar</button>
    <a class="zap" id="rc_zap" href="#">Abrir no WhatsApp</a>
  </div>
</details>"""
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Ofertas de {dia.strftime('%d/%m')}</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#f3f4f6; margin:0; padding:16px; color:#111; max-width:640px; margin:auto; }}
  h1 {{ font-size:1.3rem; margin:8px 0 4px; }}
  .sub {{ color:#555; margin:0 0 16px; font-size:.9rem; }}
  h2 {{ font-size:1.1rem; margin:24px 0 8px; }}
  h2 small {{ color:#777; font-weight:normal; }}
  .card {{ background:#fff; border-radius:12px; padding:14px; margin-bottom:12px; box-shadow:0 1px 3px #0002; }}
  .card.fixo {{ border:2px solid #f59e0b; }}
  .card.feito {{ opacity:.45; }}
  .card.feito .principal::after {{ content:" ✓"; }}
  .hora {{ font-size:.95rem; color:#1d4ed8; }}
  .alerta {{ color:#b45309; margin:6px 0 0; font-size:.9rem; }}
  pre {{ white-space:pre-wrap; font-family:inherit; font-size:.95rem; margin:8px 0 12px; }}
  .acoes {{ display:flex; gap:8px; }}
  .acoes > * {{ flex:1; text-align:center; padding:12px; border-radius:10px; font-size:.95rem; font-weight:600; }}
  .principal {{ background:#111; color:#fff; border:0; }}
  .zap {{ background:#25d366; color:#fff; text-decoration:none; }}
  .aviso {{ background:#fff3cd; padding:10px; border-radius:8px; }}
  .vazio {{ color:#777; }}
  .relampago summary {{ font-weight:600; cursor:pointer; }}
  .relampago label {{ display:block; font-size:.85rem; color:#444; margin-top:10px; }}
  .relampago input {{ display:block; width:100%; box-sizing:border-box; padding:10px; margin-top:4px; border:1px solid #ccc; border-radius:8px; font-size:1rem; }}
  .relampago > button {{ width:100%; margin-top:12px; padding:12px; border-radius:10px; font-weight:600; }}
  .dica {{ background:#e0f2fe; padding:10px; border-radius:8px; font-size:.9rem; }}
</style>
</head>
<body>
<h1>Ofertas de {titulo_dia}</h1>
<p class="sub">Atualizada em {gerado}</p>
<p class="dica">Para agendar: toque em <b>Copiar</b>, cole no grupo, <b>segure o botão de enviar</b> e escolha o horário indicado no cartão.</p>
{avisos_html}
{relampago}
{''.join(blocos)}
<script>
  const LINKS = {links_js};
  function montarCupom() {{
    const v = id => document.getElementById(id).value.trim();
    const codigo = v("rc_codigo"), desc = v("rc_desc"), min = v("rc_min"), ate = v("rc_ate"), obs = v("rc_obs");
    const l = ["⚡ *CUPOM RELÂMPAGO NA SHOPEE!*", ""];
    if (desc) l.push("🎟️ *" + desc + "*" + (min ? " em compras acima de R$ " + min.replace(/^R\\$\\s*/, "") : ""));
    else if (min) l.push("🎟️ Compras acima de R$ " + min.replace(/^R\\$\\s*/, ""));
    if (ate) l.push("⏰ Vale até " + ate);
    if (obs) l.push("ℹ️ " + obs);
    l.push("");
    if (codigo) {{
      l.push("🔑 Código: *" + codigo.toUpperCase() + "*");
      if (LINKS.codigo) l.push("👉 Insira o código aqui: " + LINKS.codigo);
    }} else if (LINKS.cupons) {{
      l.push("👉 Resgate aqui: " + LINKS.cupons);
    }}
    l.push("", "_Corre que esses cupons acabam rápido!_");
    const msg = l.join("\\n");
    document.getElementById("rc_msg").textContent = msg;
    document.getElementById("rc_zap").href = "https://wa.me/?text=" + encodeURIComponent(msg);
    document.getElementById("rc_acoes").hidden = false;
  }}
  function copiarCupom(b) {{
    navigator.clipboard.writeText(document.getElementById("rc_msg").textContent).then(() => b.textContent = "Copiado!");
  }}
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
    grupos = config["grupos"]
    padrao = grupos[0]["id"]
    por_nome = {sem_acento(g["id"]): g for g in grupos}
    estado = carregar_estado()
    dia = dia_alvo(config)
    avisos = []
    print(f"Preparando ofertas de {dia.strftime('%d/%m/%Y')}")

    def tentar(nome, funcao, *args):
        try:
            return funcao(*args)
        except Exception as erro:
            avisos.append(f"Não consegui ler a aba {nome} da planilha: {erro}")
            return []

    banco = tentar("Banco", ler_banco, config)
    ofertas = tentar("Ofertas", ler_ofertas, config)
    cupons = tentar("Cupons", ler_cupons, config, dia)
    if not config.get("link_cupons"):
        avisos.append("Falta o link da página de cupons da Shopee (campo link_cupons do config.json).")

    candidatas = {g["id"]: [] for g in grupos}
    for o in banco + ofertas:
        chave = sem_acento(o["grupo"]) or sem_acento(padrao)
        g = por_nome.get(chave)
        if not g:  # grupo novo escrito na planilha: cria sozinho, com o padrão
            g = {"id": o["grupo"].strip(), "nome": o["grupo"].strip(), "emoji": "🔥", "ofertas_por_dia": 12}
            grupos.append(g)
            por_nome[chave] = g
            candidatas[g["id"]] = []
        candidatas[g["id"]].append(o)
    if shopee_configurada():
        for g in grupos:
            if g.get("shopee"):
                candidatas[g["id"]] += ofertas_da_shopee(g)

    pedidas = {g["id"]: quantidade_do_dia(config, g, dia) for g in grupos}
    marca = assinatura([candidatas, pedidas, config.get("dias_sem_repetir", 2)])
    registro = estado["dias"].get(dia.isoformat())

    if registro and registro.get("assinatura") == marca:
        print("A planilha não mudou: mantendo a seleção já feita.")
    else:
        print("Planilha nova ou alterada: fazendo a seleção." if registro else "Fazendo a seleção.")
        postados = estado["postados"]
        for k in [k for k, d in postados.items() if d == dia.isoformat()]:
            del postados[k]  # desfaz a seleção anterior deste mesmo dia
        selecao = {}
        for g in grupos:
            escolhidas = escolher(candidatas[g["id"]], postados, dia, pedidas[g["id"]],
                                  int(config.get("dias_sem_repetir", 2)))
            for o in escolhidas:
                postados[o["id"]] = dia.isoformat()
            selecao[g["id"]] = escolhidas
            print(f"  {g['nome']}: {len(escolhidas)} de {pedidas[g['id']]}")
        registro = {"assinatura": marca, "selecao": selecao}
        estado["dias"][dia.isoformat()] = registro

    # limpeza: guarda só os últimos dias de seleção e 90 dias de histórico
    for d in sorted(estado["dias"])[:-3]:
        del estado["dias"][d]
    corte = (dia - datetime.timedelta(days=90)).isoformat()
    estado["postados"] = {k: d for k, d in estado["postados"].items() if d >= corte}

    secoes = []
    msg_cupons = mensagem_cupons(config, cupons, dia)
    for g in grupos:
        itens = registro["selecao"].get(g["id"], [])
        if not itens and not candidatas[g["id"]]:
            continue  # grupo ainda sem produtos: não aparece
        secoes.append({"grupo": g, "config": config, "msg_cupons": msg_cupons, "pedidas": pedidas[g["id"]],
                       "itens": list(zip(horarios(config, len(itens)), itens))})

    ARQ_PAGINA.parent.mkdir(exist_ok=True)
    ARQ_PAGINA.write_text(gerar_pagina(dia, secoes, avisos, config), encoding="utf-8")
    salvar_estado(estado)
    for a in avisos:
        print("AVISO:", a)
    print(f"Página gerada em {ARQ_PAGINA}")


if __name__ == "__main__":
    main()
