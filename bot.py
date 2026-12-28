"""
Bot de ofertas para grupos de WhatsApp (modelo semiautomático) — versão 4.

Roda 4 vezes por dia (horários no .github/workflows/ofertas.yml):

  00h01 — SELEÇÃO do dia:
    1. lê a planilha (abas Ofertas, Banco e Cupons) e busca ofertas na API da Shopee;
    2. por grupo: até `da_api` ofertas da API primeiro (maior desconto, depois mais vendidos),
       e completa com a planilha (Banco > "uso e indico" > resto), em rodízio;
    3. confere na API o preço de hoje dos itens da planilha (coluna item_id) e já
       coloca o preço atual na mensagem; item esgotado/fora do ar é trocado por outro.

  9h, 13h e 18h — CONFERÊNCIA (não refaz a seleção):
    1. confere o preço de cada oferta do dia: ⚠️ subiu / acabou, 🔥 baixou mais;
    2. acrescenta uma leva nova (`extras_por_conferencia` por grupo) do que entrou em
       promoção na API, sem repetir;
    3. a página mostra a hora da última conferência.

  Botão "Run workflow": faz uma conferência. Marcando "Refazer a seleção do dia",
  refaz a seleção (use só se mudou a planilha e quer outra seleção).

Só usa bibliotecas que já vêm com o Python (não precisa instalar nada).
"""

import math
import csv
import datetime
import hashlib
import html
import io
import json
import os
import re
import time
import unicodedata
import urllib.error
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
NAO = ("", "nao", "n", "-")


# ---------------------------------------------------------------- utilidades

def agora() -> datetime.datetime:
    return datetime.datetime.now(FUSO_BR)


def sem_acento(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    return "".join(c for c in texto if not unicodedata.combining(c)).strip().lower()


def numero(valor, padrao=0.0) -> float:
    """Entende 32,90 / 32.90 / R$ 1.234,56 / 44%."""
    if isinstance(valor, (int, float)):
        return float(valor)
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
    req = urllib.request.Request(url, headers={"User-Agent": "bot-ofertas/4.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8-sig")


def ler_csv(texto: str) -> list:
    linhas = []
    for linha in csv.DictReader(io.StringIO(texto)):
        linhas.append({sem_acento(k).replace(" ", "_"): (v or "").strip() for k, v in linha.items() if k})
    return linhas


def eh_exemplo(*textos) -> bool:
    return any("exemplo" in sem_acento(t) for t in textos)


def so_digitos(texto) -> str:
    return re.sub(r"\D", "", str(texto or ""))


def carregar_estado() -> dict:
    estado = {}
    if ARQ_ESTADO.exists():
        try:
            estado = json.loads(ARQ_ESTADO.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            estado = {}
    if not isinstance(estado.get("postados"), dict) or "dias" not in estado:
        estado = {"postados": {}, "dias": {}}  # formato antigo: começa do zero
    estado.setdefault("item_ids", {})
    estado.setdefault("ml", {})
    return estado


def salvar_estado(estado: dict) -> None:
    ARQ_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- planilha

def url_aba(config: dict, aba: str) -> str:
    base = config.get("planilha_publicada", "").strip()
    gid = config.get("abas", {}).get(aba)
    if not base or gid in (None, ""):
        return ""
    return f"{base}?gid={gid}&single=true&output=csv"


def definir_preco(o: dict, preco, preco_antigo="") -> None:
    """Grava preço e preço antigo e recalcula o desconto."""
    p, a = numero(preco), numero(preco_antigo)
    desconto = round((1 - p / a) * 100) if a > p > 0 else 0
    if desconto > 75:  # desconto alto demais costuma ser preço "inflado"
        preco_antigo, desconto = "", 0
    if desconto <= 0:
        preco_antigo = ""
    o["preco"], o["preco_antigo"], o["desconto"] = preco, preco_antigo, desconto


def oferta(link, titulo, preco, preco_antigo="", cupom="", observacao="", loja="", grupo="",
           origem="planilha", destaque="", indica="", item_id="") -> dict:
    o = {
        "id": link, "link": link, "titulo": titulo, "cupom": cupom, "observacao": observacao,
        "loja": loja, "grupo": grupo, "origem": origem, "destaque": destaque, "indica": indica,
        "item_id": so_digitos(item_id), "imagem": "", "avaliacao": None, "vendidos": None,
    }
    definir_preco(o, preco, preco_antigo)
    return o


def indica_sim(o: dict) -> bool:
    return sem_acento(o.get("indica")) not in NAO


_AUTO = {}  # links da Shopee completados pela API nesta execução


def ler_ofertas(config: dict) -> list:
    url = url_aba(config, "ofertas")
    if not url:
        return []
    saida = []
    for l in ler_csv(baixar_texto(url)):
        ml = eh_ml(l.get("link"))
        if not l.get("link") or (not l.get("titulo") and not ml) or eh_exemplo(l.get("titulo", ""), l["link"]):
            continue
        o = oferta(l["link"], l.get("titulo", ""), l.get("preco", ""), l.get("preco_antigo", ""),
                   l.get("cupom", ""), l.get("observacao", ""), l.get("loja", ""), l.get("grupo", ""),
                   destaque=l.get("destaque", ""), indica=l.get("indica", ""),
                   item_id=l.get("item_id", ""))
        if ml and not completar_ml(o):
            continue  # não deu para ler a página e a planilha não tem título/preço
        if not ml and not o["titulo"]:
            if l["link"] not in _AUTO:
                _AUTO[l["link"]] = dict(o) if completar_shopee(o) else None
            if not _AUTO[l["link"]]:
                continue
            o = dict(_AUTO[l["link"]])
        saida.append(o)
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
        saida.append(oferta(l["link"], l["titulo"], l.get("preco_atual", ""), l.get("preco_normal", ""), "",
                            "", l.get("loja", ""), l.get("grupo", ""), origem="banco",
                            indica=l.get("indica", ""), item_id=l.get("item_id", "")))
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


# ---------------------------------------------------------------- API Shopee

def shopee_configurada() -> bool:
    return bool(os.environ.get("SHOPEE_APP_ID") and os.environ.get("SHOPEE_SECRET"))


def _shopee_uma_vez(query: str) -> dict:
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


def shopee_consulta(query: str) -> dict:
    """Repete até 4 vezes nos erros passageiros da Shopee (10000 / 10030)."""
    espera = (3, 6, 9)
    for tentativa in range(4):
        time.sleep(1)  # 1 s entre consultas
        try:
            return _shopee_uma_vez(query)
        except (RuntimeError, urllib.error.URLError, TimeoutError) as erro:
            passageiro = any(c in str(erro) for c in ("10000", "10030", "timed out", "50"))
            if tentativa == 3 or not passageiro:
                raise
            time.sleep(espera[tentativa])


CAMPOS = "itemId productName priceMin priceDiscountRate commissionRate ratingStar sales imageUrl offerLink"


def preco_antigo_da_taxa(preco: float, taxa) -> str:
    t = numero(taxa)
    if 0 < t < 100:
        return f"{preco / (1 - t / 100):.2f}"
    return ""


def ofertas_da_shopee(grupo: dict) -> list:
    regras = grupo.get("shopee", {})
    vistos, saida = set(), []
    for palavra in regras.get("palavras_chave", []):
        query = ("{ productOfferV2(keyword: %s, sortType: 2, page: 1, limit: 30) { nodes { %s } } }"
                 % (json.dumps(palavra, ensure_ascii=False), CAMPOS))
        try:
            nos = shopee_consulta(query)["productOfferV2"]["nodes"] or []
        except Exception as erro:
            print(f"  ! falha ao buscar '{palavra}': {erro}")
            continue
        aproveitados = 0
        for n in nos:
            item = str(n.get("itemId"))
            if item in vistos:
                continue
            vistos.add(item)
            avaliacao, vendidos = numero(n.get("ratingStar")), int(numero(n.get("sales")))
            if avaliacao < regras.get("avaliacao_minima", 0) or vendidos < regras.get("vendas_minimas", 0):
                continue
            preco = numero(n.get("priceMin"))
            hist = avaliar_preco(item, preco)
            registrar_preco(item, preco)
            o = oferta(n.get("offerLink", ""), (n.get("productName") or "").strip(), f"{preco:.2f}",
                       preco_antigo_da_taxa(preco, n.get("priceDiscountRate")),
                       loja="Shopee", grupo=grupo["id"], origem="api", item_id=item)
            usar_historico(o, hist)
            preco_bom = hist.get("nivel") in ("otimo", "bom")
            if hist.get("nivel") == "caro" or (o["desconto"] < grupo.get("desconto_minimo", 0) and not preco_bom):
                continue
            o.update({"id": f"shopee:{item}", "imagem": n.get("imageUrl", ""),
                      "avaliacao": avaliacao, "vendidos": vendidos, "busca": palavra})
            saida.append(o)
            aproveitados += 1
        print(f"  API '{palavra}': {len(nos)} encontrados, {aproveitados} aproveitados")
    nota = {"otimo": 2, "bom": 1}
    saida.sort(key=lambda o: (nota.get((o.get("hist") or {}).get("nivel"), 0), o["desconto"], o["vendidos"] or 0),
               reverse=True)
    return saida


def descobrir_item_id(o: dict, cache: dict) -> str:
    """Item sem item_id na planilha: tenta descobrir abrindo o link curto (s.shopee.com.br)."""
    if o.get("item_id"):
        return o["item_id"]
    link = o.get("link", "")
    if cache.get(link):
        o["item_id"] = cache[link]
        return cache[link]
    padroes = (r"shopee\.com\.br/[^/?#]+/\d{4,}/(\d{6,})", r"i\.\d+\.(\d+)", r"itemid=(\d+)")

    def achar(texto):
        for p in padroes:
            m = re.search(p, texto, re.I)
            if m:
                return m.group(1)
        return ""
    item = ""

    class SemSeguir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    abridor = urllib.request.build_opener(SemSeguir)
    url = link
    try:
        for _ in range(5):
            item = achar(url)
            if item:
                break
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with abridor.open(req, timeout=15) as r:
                    item = achar(r.read(200000).decode("utf-8", "ignore"))
                break
            except urllib.error.HTTPError as e:
                destino = e.headers.get("Location")
                if not destino:
                    break
                url = urllib.parse.urljoin(url, destino)
    except Exception as erro:
        print(f"  ! não consegui abrir {link}: {erro}")
    if item:
        cache[link] = item  # só guarda o que deu certo (o que falhou tenta de novo depois)
        o["item_id"] = item
    else:
        print(f"  ! não achei o código do produto em {link} (parou em {url[:80]})")
    return item


# ---------------------------------------------------------------- Mercado Livre
# Links do Mercado Livre entram pela aba Ofertas da planilha. Basta colar o link (meli.la/... ou o
# link do produto) e o grupo: o bot abre a página e lê título, preço, preço antigo e foto.
# Não há API de afiliados do ML: a conferência de preço também é feita abrindo a página.

ML_REGEX = re.compile(r"(meli\.la|mercadoli[vb]re\.com|mercadolibre\.com)", re.I)
UA_NAVEGADOR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_ML = {"rodada": {}, "guardado": {}, "falhas": [], "ids": {}}  # guardado = estado["ml"] (fica entre execuções)


def eh_ml(o_ou_link) -> bool:
    link = o_ou_link.get("link", "") if isinstance(o_ou_link, dict) else str(o_ou_link or "")
    return bool(ML_REGEX.search(link))


def _ml_valor(texto):
    try:
        return float(str(texto).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def ler_pagina_ml(pagina: str, url_final: str) -> dict:
    """Tira título, preço, preço antigo, foto, código MLB e disponibilidade do HTML."""
    info = {"titulo": "", "preco": 0.0, "preco_antigo": 0.0, "imagem": "", "mlb": "", "esgotado": False}
    for bloco in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', pagina, re.S | re.I):
        try:
            dados = json.loads(bloco)
        except json.JSONDecodeError:
            continue
        for d in (dados if isinstance(dados, list) else [dados]):
            if not isinstance(d, dict) or "Product" not in str(d.get("@type")):
                continue
            info["titulo"] = info["titulo"] or html.unescape(str(d.get("name") or "")).strip()
            img = d.get("image")
            info["imagem"] = info["imagem"] or (img[0] if isinstance(img, list) and img else img or "")
            ofertas = d.get("offers") or {}
            ofertas = ofertas[0] if isinstance(ofertas, list) and ofertas else ofertas
            if isinstance(ofertas, dict):
                info["preco"] = info["preco"] or _ml_valor(ofertas.get("price") or ofertas.get("lowPrice"))
                if "OutOfStock" in str(ofertas.get("availability")):
                    info["esgotado"] = True
            info["mlb"] = info["mlb"] or str(d.get("sku") or d.get("productID") or "")

    def meta(nome):
        m = re.search(r'<meta[^>]+(?:property|name|itemprop)="%s"[^>]+content="([^"]*)"' % nome, pagina, re.I)
        return html.unescape(m.group(1)).strip() if m else ""

    og = re.sub(r"\s*\|\s*Mercado Livre.*$", "", meta("og:title"))
    # link meli.la abre o "Perfil Social" do afiliado: og:title = "Nome do produto - R$ 74,90"
    m = re.match(r"^(.*?)\s+-\s+R\$\s*([\d.]+(?:,\d{1,2})?)\s*$", og)
    if m:
        og = m.group(1)
        info["preco"] = info["preco"] or numero(m.group(2))
    info["titulo"] = info["titulo"] or og
    info["imagem"] = info["imagem"] or meta("og:image")
    info["preco"] = info["preco"] or _ml_valor(meta("price"))
    social = "/social/" in url_final
    # na página social os "Antes:" são de OUTROS produtos (sugestões): não usar
    m = None if social else re.search(r'aria-label="Antes:\s*([\d.]+)\s*rea(?:is|les)(?:\s*co[mn]\s*(\d+)\s*centavos)?',
                                      pagina, re.I)
    if m:
        info["preco_antigo"] = float(m.group(1).replace(".", "")) + int(m.group(2) or 0) / 100
    elif not social:
        m = re.search(r'"original_price"\s*:\s*([\d.]+)', pagina)
        info["preco_antigo"] = _ml_valor(m.group(1)) if m else 0.0
    if not re.match(r"MLB", info["mlb"], re.I):
        m = re.search(r"(MLB)-?(\d{6,})", url_final + " " + pagina[:200000], re.I)
        info["mlb"] = f"MLB{m.group(2)}" if m else ""
    info["mlb"] = info["mlb"].upper().replace("-", "")
    if re.search(r"(Anúncio pausado|Este anúncio foi finalizado|Publicación pausada|Publicación finalizada)",
                 pagina, re.I):
        info["esgotado"] = True
    return info


def info_ml(link: str) -> dict:
    """Abre o link do ML (uma vez por execução). Devolve o dict de ler_pagina_ml ou {} se não conseguiu."""
    if link in _ML["rodada"]:
        return _ML["rodada"][link]
    info = {}
    try:
        req = urllib.request.Request(link, headers={"User-Agent": UA_NAVEGADOR,
                                                    "Accept-Language": "pt-BR,pt;q=0.9"})
        with urllib.request.urlopen(req, timeout=30) as r:
            final = r.geturl()
            pagina = r.read().decode("utf-8", "replace")
        info = ler_pagina_ml(pagina, final)
        if not info["titulo"] or info["preco"] <= 0:
            print(f"  ! ML: página sem dados do produto ({final[:90]})")
            info = {}
    except Exception as erro:
        print(f"  ! ML: não consegui abrir {link[:60]}: {erro}")
    if info:
        print(f"  ML ok: {info['titulo'][:50]} — {reais(info['preco'])}"
              f"{' (esgotado)' if info['esgotado'] else ''}")
        _ML["guardado"][link] = {k: info[k] for k in ("titulo", "imagem", "mlb")}
    else:
        _ML["falhas"].append(link)
    _ML["rodada"][link] = info
    time.sleep(1)
    return info


def completar_ml(o: dict) -> bool:
    """Link do ML na planilha: preenche o que faltar (título, preço, foto). False = não dá para usar."""
    if not o.get("loja"):
        o["loja"] = "Mercado Livre"
    guardado = _ML["guardado"].get(o["link"], {})
    if o["titulo"] and o.get("preco") and guardado:
        o["imagem"] = o.get("imagem") or guardado.get("imagem", "")
        o["item_id"] = guardado.get("mlb", "")
        return True
    info = info_ml(o["link"])
    if info:
        o["titulo"] = o["titulo"] or info["titulo"]
        o["imagem"] = info["imagem"]
        o["item_id"] = info["mlb"]
        if info["esgotado"]:
            o["esgotado_ml"] = True
        definir_preco(o, f"{info['preco']:.2f}", f"{info['preco_antigo']:.2f}" if info["preco_antigo"] else "")
        o["conferido"] = True
        return True
    o["titulo"] = o["titulo"] or guardado.get("titulo", "")
    o["imagem"] = o.get("imagem") or guardado.get("imagem", "")
    o["item_id"] = guardado.get("mlb", "")
    return bool(o["titulo"] and o.get("preco"))


def completar_shopee(o: dict) -> bool:
    """Link da Shopee colado na planilha SEM título: busca nome, preço, foto e o SEU link de
    afiliado na API (serve também para link de outro afiliado: a mensagem sai com o seu)."""
    if not shopee_configurada():
        return False
    item = descobrir_item_id(o, _ML["ids"])
    if not item:
        print(f"  ! Shopee: não achei o produto do link {o['link'][:60]}")
        return False
    query = "{ productOfferV2(itemId: %s, page: 1, limit: 1) { nodes { %s } } }" % (int(item), CAMPOS)
    try:
        nos = [n for n in (shopee_consulta(query)["productOfferV2"]["nodes"] or []) if str(n.get("itemId")) == item]
    except Exception as erro:
        print(f"  ! Shopee: falha ao completar {item}: {erro}")
        return False
    if not nos:
        print(f"  ! Shopee: produto {item} fora do ar ou sem comissão")
        return False
    n = nos[0]
    preco = numero(n.get("priceMin"))
    o["titulo"] = (n.get("productName") or "").strip()
    o["imagem"] = n.get("imageUrl", "")
    o["loja"] = o.get("loja") or "Shopee"
    if n.get("offerLink"):
        o["link"] = n["offerLink"]  # o "id" continua sendo o link da planilha
    definir_preco(o, f"{preco:.2f}", preco_antigo_da_taxa(preco, n.get("priceDiscountRate")))
    usar_historico(o, avaliar_preco(item, preco))
    registrar_preco(item, preco)
    o["conferido"], o["auto"] = True, True
    print(f"  Shopee ok: {o['titulo'][:50]} — {reais(preco)}")
    return True


def preco_atual_ml(o: dict):
    info = info_ml(o["link"])
    if not info:
        return "erro", None
    if info["esgotado"]:
        return "sumiu", None
    hist = avaliar_preco(info["mlb"], info["preco"])
    registrar_preco(info["mlb"], info["preco"])
    return "ok", {"preco": info["preco"], "taxa": None, "imagem": info["imagem"], "hist": hist,
                  "preco_antigo": f"{info['preco_antigo']:.2f}" if info["preco_antigo"] else ""}


def preco_atual(o: dict, cache: dict):
    """('ok', {preco, taxa}) | ('sumiu', None) | ('erro', None) | ('sem_id', None)"""
    if eh_ml(o):
        return preco_atual_ml(o)
    item = descobrir_item_id(o, cache)
    if not item:
        return "sem_id", None
    query = "{ productOfferV2(itemId: %s, page: 1, limit: 1) { nodes { %s } } }" % (int(item), CAMPOS)
    try:
        nos = shopee_consulta(query)["productOfferV2"]["nodes"] or []
    except Exception as erro:
        print(f"  ! falha ao conferir {item}: {erro}")
        return "erro", None
    nos = [n for n in nos if str(n.get("itemId")) == item]
    if not nos:
        return "sumiu", None
    preco = numero(nos[0].get("priceMin"))
    hist = avaliar_preco(item, preco)
    registrar_preco(item, preco)
    return "ok", {"preco": preco, "taxa": nos[0].get("priceDiscountRate"),
                  "imagem": nos[0].get("imageUrl") or "", "hist": hist}


def aplicar_preco(o: dict, info: dict) -> None:
    """Coloca o preço de agora na oferta (e o preço antigo, se der para saber)."""
    if info.get("imagem"):
        o["imagem"] = info["imagem"]
    novo = info["preco"]
    if novo <= 0:
        return
    antigo = preco_antigo_da_taxa(novo, info.get("taxa")) or info.get("preco_antigo", "")
    if not antigo and numero(o.get("preco_antigo")) > novo:
        antigo = o["preco_antigo"]
    definir_preco(o, f"{novo:.2f}", antigo)
    usar_historico(o, info.get("hist"))


# ---------------------------------------------------------------- histórico de preços
# docs/historico/AAAA-MM.json = {"mes": "AAAA-MM", "itens": {"<itemId>": {"DD": centavos}}}
# Um arquivo por mês; só o mês atual é regravado. Guarda 12 meses. Vale o menor preço do dia.

HIST_DIR = ARQ_PAGINA.parent / "historico"
HIST_MESES_GUARDAR = 12
HIST_JANELA_DIAS = 90
_HIST = {"meses": None, "mudou": set()}


def _hist_meses() -> dict:
    if _HIST["meses"] is None:
        _HIST["meses"] = {}
        if HIST_DIR.exists():
            for arq in sorted(HIST_DIR.glob("*.json")):
                try:
                    _HIST["meses"][arq.stem] = json.loads(arq.read_text(encoding="utf-8")).get("itens", {})
                except (OSError, json.JSONDecodeError):
                    pass
    return _HIST["meses"]


def chave_hist(item) -> str:
    """Shopee: só dígitos. Mercado Livre: 'MLB' + dígitos (não mistura com os ids da Shopee)."""
    t = str(item or "").strip().upper()
    return ("MLB" + so_digitos(t)) if t.startswith("MLB") else so_digitos(t)


def registrar_preco(item, preco) -> None:
    item, preco = chave_hist(item), numero(preco)
    if not item or preco <= 0:
        return
    hoje = agora().date()
    mes, dd = hoje.strftime("%Y-%m"), hoje.strftime("%d")
    centavos = int(round(preco * 100))
    dias = _hist_meses().setdefault(mes, {}).setdefault(item, {})
    if dd not in dias or centavos < dias[dd]:
        dias[dd] = centavos
        _HIST["mudou"].add(mes)


def avaliar_preco(item, preco) -> dict:
    """Compara o preço de agora com os últimos 90 dias (sem contar hoje).
    nivel: otimo (menor preço do período) | bom (≥10% abaixo do normal) | normal | caro (≥5% acima)
    falso=True: com 14+ dias de histórico o preço não está abaixo do normal → o "De R$" da loja não vale."""
    item, preco = chave_hist(item), numero(preco)
    if not item or preco <= 0:
        return {}
    hoje = agora().date()
    inicio = hoje - datetime.timedelta(days=HIST_JANELA_DIAS)
    serie = []
    for mes, itens in _hist_meses().items():
        for dd, centavos in (itens.get(item) or {}).items():
            try:
                d = datetime.date(int(mes[:4]), int(mes[5:7]), int(dd))
            except ValueError:
                continue
            if inicio <= d < hoje:
                serie.append((d, centavos / 100))
    n = len(serie)
    if n < 7:
        return {"dias": n, "nivel": "", "selo": ""}
    valores = sorted(v for _, v in serie)
    meio = n // 2
    mediana = valores[meio] if n % 2 else (valores[meio - 1] + valores[meio]) / 2
    minimo = valores[0]
    span = min(HIST_JANELA_DIAS, (hoje - min(d for d, _ in serie)).days)
    nivel, selo = "normal", ""
    if preco <= minimo + 0.01 and preco < mediana * 0.97:
        nivel, selo = "otimo", f"🏆 Menor preço em {span} dias"
    elif preco <= mediana * 0.90:
        nivel, selo = "bom", f"📉 {round((1 - preco / mediana) * 100)}% abaixo do preço normal"
    elif preco >= mediana * 1.05:
        nivel = "caro"
    return {"dias": n, "periodo": span, "minimo": round(minimo, 2), "normal": round(mediana, 2),
            "nivel": nivel, "selo": selo, "falso": n >= 14 and nivel in ("normal", "caro")}


def salvar_historico() -> None:
    meses = _hist_meses()
    HIST_DIR.mkdir(parents=True, exist_ok=True)
    for mes in sorted(_HIST["mudou"]):
        (HIST_DIR / f"{mes}.json").write_text(
            json.dumps({"mes": mes, "itens": meses.get(mes, {})}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
    hoje = agora().date()
    a, m = hoje.year, hoje.month - (HIST_MESES_GUARDAR - 1)
    while m <= 0:
        a, m = a - 1, m + 12
    corte = f"{a:04d}-{m:02d}"
    for arq in HIST_DIR.glob("*.json"):
        if arq.stem < corte:
            try:
                arq.unlink()
            except OSError:
                pass
    if _HIST["mudou"]:
        total = sum(len(v) for v in meses.values())
        print(f"Histórico de preços salvo ({', '.join(sorted(_HIST['mudou']))}; {total} registros produto/mês)")


def usar_historico(o: dict, hist: dict) -> None:
    """Guarda a avaliação na oferta e tira o "De R$" quando o histórico mostra que o desconto não é real."""
    if not hist:
        return
    o["hist"] = hist
    if hist.get("falso") and o.get("preco_antigo"):
        definir_preco(o, o["preco"], "")


# ---------------------------------------------------------------- seleção

def quantidade_do_dia(config: dict, grupo: dict, dia: datetime.date) -> int:
    especiais = config.get("dias_especiais", {})
    return int(especiais.get(dia.isoformat(), grupo.get("ofertas_por_dia", 12)))


def minutos(h: str) -> int:
    hh, mm = h.split(":")
    return int(hh) * 60 + int(mm)


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def horarios(config: dict, n: int) -> list:
    """Espalha n horários entre o início e o fim do dia (de 5 em 5 minutos)."""
    ini, fim = minutos(config.get("horario_inicio", "08:00")), minutos(config.get("horario_fim", "22:00"))
    if n <= 1:
        return [hhmm(ini)][:n]
    passo = (fim - ini) / (n - 1)
    return [hhmm(int(round((ini + passo * i) / 5) * 5)) for i in range(n)]


def horarios_extras(config: dict, n: int) -> list:
    """Horários para a leva nova: a partir de daqui a 20 min, de 30 em 30 min."""
    a = agora()
    ini = max(minutos(config.get("horario_inicio", "08:00")), a.hour * 60 + a.minute + 20)
    ini = int((ini + 4) // 5 * 5)
    fim = minutos(config.get("horario_fim", "22:00"))
    return [hhmm(ini + 30 * i) if ini + 30 * i <= fim else "o quanto antes" for i in range(n)]


def ordenar(candidatas: list, postados: dict, dia: datetime.date, folga: int, so_livres=False) -> list:
    """Rodízio: Banco (POSTAR) > "uso e indico" > resto; nunca postadas primeiro, na ordem
    da planilha; depois as postadas há mais tempo. O que saiu nos últimos `folga` dias
    fica no fim (ou de fora, com so_livres)."""
    limite = (dia - datetime.timedelta(days=folga)).isoformat()
    hoje_iso = dia.isoformat()
    vistos, livres, recentes = set(), [], []
    for pos, o in enumerate(candidatas):
        if not o["link"] or o["id"] in vistos:
            continue
        vistos.add(o["id"])
        ultimo = postados.get(o["id"]) or ""
        if ultimo >= hoje_iso:
            ultimo = ""  # marca de uma seleção antiga deste mesmo dia
        prioridade = 0 if o["origem"] == "banco" else (1 if indica_sim(o) or eh_ml(o) or o.get("auto") else 2)
        item = (prioridade, ultimo, pos, o)
        (recentes if ultimo and ultimo >= limite else livres).append(item)
    livres.sort(key=lambda t: (t[0], t[1], t[2]))
    recentes.sort(key=lambda t: (t[1], t[2]))
    return [t[3] for t in (livres if so_livres else livres + recentes)]


def palavras_do_titulo(titulo: str) -> set:
    return {p for p in re.findall(r"[a-z0-9]+", sem_acento(titulo)) if len(p) >= 3}


def parecidos(a: str, b: str) -> bool:
    """Títulos quase iguais (ex.: o mesmo produto em duas lojas)."""
    pa, pb = palavras_do_titulo(a), palavras_do_titulo(b)
    if not pa or not pb:
        return False
    return len(pa & pb) / min(len(pa), len(pb)) >= 0.7


def bloqueado(o: dict, bloqueadas: list) -> str:
    """Compara palavras inteiras ('lula' não pega 'celular')."""
    def normal(t):
        return " " + " ".join(re.findall(r"[a-z0-9]+", sem_acento(t))) + " "
    titulo = normal(o.get("titulo"))
    for p in bloqueadas:
        if normal(p).strip() and normal(p) in titulo:
            return p
    return ""


def aceitavel(o: dict, ja: list, bloqueadas: list) -> bool:
    motivo = bloqueado(o, bloqueadas)
    if motivo:
        print(f"  - bloqueado ('{motivo}'): {o['titulo'][:60]}")
        return False
    for outro in ja:
        if parecidos(o["titulo"], outro["titulo"]):
            print(f"  - parecido com outro já escolhido: {o['titulo'][:60]}")
            return False
    return True


def lista_bloqueadas(config: dict, g: dict) -> list:
    return list(config.get("palavras_bloqueadas", [])) + list(g.get("palavras_bloqueadas", []))


# ---- mix de faixas de preço (iscas para ganhar cliques + poucos caros para comissão)
NOMES_FAIXA = {"isca": "🎣 Isca (para ganhar o clique)", "medio": "⚖️ Preço médio", "eletro": "🏠 Eletrodoméstico (preço bom)", "caro": "💰 Comissão (produto caro)"}


def da_categoria(o: dict, f: dict) -> bool:
    """Faixa por categoria (ex.: eletro): observação da planilha começa com uma das categorias
    ou o título tem uma das palavras; e o preço é pelo menos preco_min."""
    if numero(o.get("preco")) < numero(f.get("preco_min", 0)):
        return False
    obs = sem_acento(o.get("observacao"))
    if any(obs.startswith(sem_acento(c)) for c in f.get("categorias", [])):
        return True
    tit = " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(o.get("titulo"))) + " "
    return any(" " + re.sub(r"[^a-z0-9]+", " ", sem_acento(w)).strip() + " " in tit for w in f.get("palavras", []))


def faixa_de(o: dict, mix: list):
    for f in mix:  # faixas por categoria valem antes das de preço
        if (f.get("categorias") or f.get("palavras")) and da_categoria(o, f):
            return f
    p = numero(o.get("preco"))
    for f in mix:
        if f.get("categorias") or f.get("palavras"):
            continue
        if "ate" not in f or p <= numero(f["ate"]):
            return f
    return None


def cotas_do_mix(g: dict, dia, n: int):
    """Quantas ofertas de cada faixa hoje (dias 1 a 10 usam qtd_inicio_mes), ajustado para somar n."""
    mix = g.get("mix")
    if not mix:
        return None, None
    q = {f["nome"]: int(f.get("qtd_inicio_mes", f.get("qtd", 0)) if dia.day <= 10 else f.get("qtd", 0))
         for f in mix}
    soma = sum(q.values()) or 1
    if soma != n:
        q = {k: int(round(v * n / soma)) for k, v in q.items()}
        q[mix[0]["nome"]] += n - sum(q.values())
    return mix, q


def preco_bom_ok(o: dict, f: dict) -> bool:
    if not f.get("so_preco_bom"):
        return True
    h = o.get("hist") or {}
    # muito vendido (campo "popular" da faixa): basta não estar acima do preço normal
    if f.get("popular") and h.get("nivel") != "caro" and vendidos_de(o) >= f["popular"]:
        return True
    if h.get("dias", 0) >= 7:
        return h.get("nivel") in ("otimo", "bom")
    return o.get("desconto", 0) >= 20  # sem histórico ainda: exige desconto de pelo menos 20%


# ---- temas (categorias) e popularidade: variedade no dia
def _limpo(texto) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", sem_acento(texto)).strip() + " "


def tem_palavra(texto_limpo: str, palavras: list) -> bool:
    return any(_limpo(p) in texto_limpo for p in palavras)


def tema_de(o: dict, g: dict) -> str:
    """Tema da oferta: 1º palavras no título, 2º categoria da planilha, 3º palavra buscada na API."""
    temas = g.get("temas", [])
    titulo = _limpo(o.get("titulo"))
    for t in temas:
        if tem_palavra(titulo, t.get("palavras", [])):
            return t["nome"]
    categoria = sem_acento((o.get("observacao") or "").split(";")[0])
    for t in temas:
        if categoria and categoria in [sem_acento(c) for c in t.get("categorias", [])]:
            return t["nome"]
    busca = _limpo(o.get("busca"))
    for t in temas:
        if tem_palavra(busca, t.get("palavras", [])):
            return t["nome"]
    return "Outros"


def em_epoca(t: dict, dia) -> bool:
    return dia.month in t.get("meses", [])


def maximo_do_tema(nome: str, g: dict, dia) -> int:
    """Limite de ofertas do tema no dia (na época do tema, uma a mais)."""
    padrao = int(g.get("max_por_tema", 3))
    for t in g.get("temas", []):
        if t["nome"] == nome:
            return int(t.get("max", padrao)) + (1 if em_epoca(t, dia) else 0)
    return padrao


def tipo_repetido(o: dict, ja: list, g: dict) -> bool:
    """tipos_unicos: no máximo um produto de cada tipo por dia (ex.: um só fone)."""
    titulo = _limpo(o.get("titulo"))
    for palavras in g.get("tipos_unicos", []):
        if tem_palavra(titulo, palavras) and any(tem_palavra(_limpo(x.get("titulo")), palavras) for x in ja):
            return True
    return False


def vendidos_de(o: dict) -> int:
    """Vendas: da API ou da observação da planilha ("...; 30mil+ vendidos; ...")."""
    if o.get("vendidos"):
        return int(o["vendidos"])
    m = re.search(r"([\d.,]+)\s*(mil|mi)?\+?\s*vendidos", sem_acento(o.get("observacao")))
    if not m:
        return 0
    return int(numero(m.group(1).replace(".", "")) * {"mil": 1000, "mi": 1000000}.get(m.group(2), 1))


def usar_ultimo_preco(o: dict) -> None:
    """Item da planilha: troca o preço antigo da planilha pelo último do histórico (sem gastar consulta)."""
    chave = chave_hist(o.get("item_id"))
    for mes, itens in sorted(_hist_meses().items(), reverse=True) if chave else []:
        dias = itens.get(chave)
        if dias:
            preco = dias[max(dias)] / 100
            definir_preco(o, f"{preco:.2f}", o.get("preco_antigo"))
            o["hist"] = avaliar_preco(chave, preco)
            return


def interesse(o: dict) -> float:
    """Nota de interesse: mais vendidos primeiro, com ajuda do preço bom e do desconto."""
    nivel = {"otimo": 0.8, "bom": 0.5, "caro": -1.0}.get((o.get("hist") or {}).get("nivel"), 0)
    bobagem = -0.7 if numero(o.get("preco")) < 12 else 0  # baratinho demais raramente chama atenção
    return math.log10(vendidos_de(o) + 1) + nivel + bobagem + min(o.get("desconto") or 0, 50) / 100


def variar_temas(lista: list, g: dict, dia) -> list:
    """Intercala os temas (um de cada por vez), com os de mais interesse primeiro em cada um.
    A cada dia começa por um tema diferente; os que estão na época vêm antes."""
    if not g.get("temas"):
        return lista
    por_tema = {}
    for o in lista:
        o["tema"] = tema_de(o, g)
        por_tema.setdefault(o["tema"], []).append(o)
    for itens in por_tema.values():
        itens.sort(key=interesse, reverse=True)
    nomes = [t["nome"] for t in g["temas"]] + ["Outros"]
    giro = dia.toordinal() * 5 % len(nomes)
    nomes = nomes[giro:] + nomes[:giro]
    epoca = {t["nome"] for t in g["temas"] if em_epoca(t, dia)}
    nomes.sort(key=lambda n: n not in epoca)
    filas = [por_tema[n] for n in nomes if n in por_tema]
    return [f[i] for i in range(max(map(len, filas), default=0)) for f in filas if i < len(f)]


def espalhar(escolhidas: list) -> list:
    """Ordem do dia: evita dois temas iguais seguidos e alterna as faixas de preço."""
    resto, saida, total, usadas = list(escolhidas), [], {}, {}
    for o in resto:
        total[o.get("faixa")] = total.get(o.get("faixa"), 0) + 1
    while resto:
        ultimos = [x.get("tema") for x in saida[-2:]]
        o = min(resto, key=lambda x: (x.get("tema") in ultimos,
                                      (usadas.get(x.get("faixa"), 0) + 0.5) / total[x.get("faixa")]))
        resto.remove(o)
        usadas[o.get("faixa")] = usadas.get(o.get("faixa"), 0) + 1
        saida.append(o)
    return saida


def selecionar_grupo(g: dict, planilha: list, da_api_lista: list, estado: dict, dia, n: int,
                     folga: int, api: bool, config: dict) -> list:
    postados, cache = estado["postados"], estado["item_ids"]
    escolhidas = []
    bloqueadas = lista_bloqueadas(config, g)
    limite_api = int(g.get("da_api", 8))
    mix, cotas = cotas_do_mix(g, dia, n)
    usadas, por_tema = {}, {}
    variado = bool(g.get("temas"))
    if variado:
        for o in planilha:
            if not o.get("conferido"):
                usar_ultimo_preco(o)
        planilha, da_api_lista = variar_temas(planilha, g, dia), variar_temas(da_api_lista, g, dia)
    # títulos parecidos com os dos últimos dias também ficam de fora
    anteriores = [x for d, r in estado["dias"].items() if variado and d < dia.isoformat()
                  for x in (r.get("selecao") or {}).get(g["id"], [])]

    def variado_ok(o, livre=False) -> bool:
        if not variado:
            return True
        if tipo_repetido(o, escolhidas, g):
            return False
        return livre or por_tema.get(o["tema"], 0) < maximo_do_tema(o["tema"], g, dia)

    def cabe(o, forcar=False, antes=False) -> bool:
        if not mix:
            return True
        f = faixa_de(o, mix)
        if not f:
            return False
        # item da planilha ainda sem preço de hoje: deixa passar para conferir (e checa de novo depois)
        # (se o histórico já mostra que o preço não está bom, nem gasta a consulta)
        adiar = (antes and api and f.get("so_preco_bom") and o.get("origem") != "api" and not o.get("conferido")
                 and (o.get("hist") or {}).get("dias", 0) < 7)
        if not preco_bom_ok(o, f) and not adiar:
            return False
        if forcar:
            if variado and forcar == "medio":
                return f["nome"] == "medio"
            return "ate" in f  # completando: só iscas e médios
        return usadas.get(f["nome"], 0) < cotas.get(f["nome"], 0)

    def escolher(o) -> None:
        if mix:
            f = faixa_de(o, mix)
            o["faixa"] = f["nome"]
            usadas[f["nome"]] = usadas.get(f["nome"], 0) + 1
        por_tema[o.get("tema")] = por_tema.get(o.get("tema"), 0) + 1
        escolhidas.append(o)

    if mix and not variado:  # iscas: os mais vendidos primeiro
        nota = {"otimo": 2, "bom": 1}
        da_api_lista = sorted(da_api_lista, key=lambda o: (nota.get((o.get("hist") or {}).get("nivel"), 0),
                                                           o.get("vendidos") or 0), reverse=True)
    for o in ordenar(da_api_lista, postados, dia, folga, so_livres=True):
        if len(escolhidas) >= min(n, limite_api):
            break
        if not cabe(o) or not variado_ok(o):
            continue
        f = faixa_de(o, mix) if variado and mix else None
        if f and "ate" in f and usadas.get(f["nome"], 0) >= (cotas[f["nome"]] + 1) // 2:
            continue  # metade das iscas e médios fica para os produtos da planilha
        if aceitavel(o, anteriores + escolhidas, bloqueadas):
            escolher(o)
    da_api = len(escolhidas)
    cont = {"trocadas": 0, "conferidas": 0, "caras": 0}

    def passe(forcar, livre: bool = False) -> None:
        ids = {id(x) for x in escolhidas}
        for o in ordenar(planilha, postados, dia, folga):
            if len(escolhidas) >= n:
                break
            if id(o) in ids or not cabe(o, forcar, antes=True) or not variado_ok(o, livre):
                continue
            if not aceitavel(o, anteriores + escolhidas, bloqueadas):
                continue
            if api and cont["conferidas"] < n * 3:  # confere o preço de hoje antes de escolher
                cont["conferidas"] += 1
                resultado, info = preco_atual(o, cache)
                if resultado == "sumiu":
                    cont["trocadas"] += 1
                    print(f"  - fora do ar hoje, trocado: {o['titulo'][:60]}")
                    continue
                if resultado == "ok":
                    if (info.get("hist") or {}).get("nivel") == "caro":
                        cont["caras"] += 1
                        print(f"  - acima do preço normal, pulado: {o['titulo'][:60]}")
                        continue
                    aplicar_preco(o, info)
                    o["conferido"] = True
                    if not cabe(o, forcar):  # o preço de hoje mudou a faixa (ou não está bom)
                        continue
                elif mix and not cabe(o, forcar):  # não deu para conferir: sem preço bom comprovado
                    continue
            elif mix and not cabe(o, forcar):  # sem conferir hoje: só entra se o preço bom já é conhecido
                continue
            escolher(o)

    passe(False)
    if variado and len(escolhidas) < n:  # faltou caro/eletro: completa primeiro com preço médio
        passe("medio")
    if mix and len(escolhidas) < n:
        passe(True)
    if variado and len(escolhidas) < n:  # ainda faltou: libera o limite por tema
        passe(True, livre=True)
    if variado:
        escolhidas = espalhar(escolhidas)
    slots = horarios(config, len(escolhidas))
    if mix:  # caros perto de 12h e 20h; o resto na ordem
        alvo = [minutos(h) for h in g.get("horarios_caros", ["12:00", "20:00"])]
        livres, pos = list(range(len(slots))), {}
        for i, o in enumerate([o for o in escolhidas if o.get("faixa") == mix[-1]["nome"]]):
            j = min(livres, key=lambda k: abs(minutos(slots[k]) - alvo[i % len(alvo)]))
            livres.remove(j)
            pos[id(o)] = j
        for o, j in zip([o for o in escolhidas if id(o) not in pos], livres):
            pos[id(o)] = j
        escolhidas.sort(key=lambda o: pos[id(o)])
    for o, hora in zip(escolhidas, slots):
        o["hora"] = hora
        o["preco_base"] = numero(o["preco"])
        o["status"] = "ok"
        postados[o["id"]] = dia.isoformat()
    resumo = (" — " + ", ".join(f"{k} {usadas.get(k, 0)}/{v}" for k, v in cotas.items())) if mix else ""
    print(f"  {g['nome']}: {len(escolhidas)} de {n} ({da_api} da API; {cont['trocadas']} trocadas por estarem "
          f"fora do ar; {cont['caras']} puladas por estarem caras){resumo}")
    if variado:
        print("  temas: " + ", ".join(f"{k} {v}" for k, v in sorted(por_tema.items(), key=lambda t: -t[1])))
    return escolhidas


def conferir_dia(registro: dict, estado: dict) -> dict:
    """Confere o preço das ofertas do dia, sem trocar a seleção."""
    cont = {"ok": 0, "subiu": 0, "baixou": 0, "acabou": 0, "sem conferir": 0}
    for itens in registro["selecao"].values():
        for o in itens:
            resultado, info = preco_atual(o, estado["item_ids"])
            if resultado in ("erro", "sem_id"):
                cont["sem conferir"] += 1
                continue
            base = o.get("preco_base") or numero(o.get("preco"))
            if resultado == "sumiu":
                o["status"] = "acabou"
            else:
                novo = info["preco"]
                o["preco_agora"] = novo
                if info.get("imagem"):
                    o["imagem"] = info["imagem"]
                if novo > base * 1.02 + 0.01:
                    o["status"] = "subiu"
                elif novo < base * 0.98 - 0.01:
                    o["status"] = "baixou"
                else:
                    o["status"] = "ok"
                if abs(novo - numero(o.get("preco"))) >= 0.01:
                    aplicar_preco(o, info)
                else:
                    usar_historico(o, info.get("hist"))
                o["conferido"] = True
            cont[o["status"]] += 1
    return cont


def acrescentar_novas(g: dict, registro: dict, estado: dict, dia, folga: int, qtd: int, config: dict) -> int:
    if qtd <= 0 or not g.get("shopee"):
        return 0
    do_dia = list(registro["selecao"].get(g["id"], []))
    ids = {o["id"] for o in do_dia}
    bloqueadas = lista_bloqueadas(config, g)
    novas = []
    mix = g.get("mix")
    lista = ofertas_da_shopee(g)
    variado = bool(mix and g.get("temas"))
    if variado:  # uma de cada faixa de extras_faixas, começando pelos temas que menos saíram hoje
        por_tema = {}
        for o in do_dia:
            t = o.get("tema") or tema_de(o, g)
            por_tema[t] = por_tema.get(t, 0) + 1
        lista = variar_temas(lista, g, dia)
        lista.sort(key=lambda o: por_tema.get(o["tema"], 0))
        faixas = g.get("extras_faixas") or [mix[0]["nome"]]
        faltam = [faixas[i % len(faixas)] for i in range(qtd)]
    elif mix:  # as novas do dia são sempre iscas (baratas e muito vendidas)
        lista = sorted([o for o in lista if faixa_de(o, mix) is mix[0]],
                       key=lambda o: o.get("vendidos") or 0, reverse=True)
    for o in ordenar(lista, estado["postados"], dia, folga, so_livres=True):
        if len(novas) >= qtd:
            break
        if variado:
            f = faixa_de(o, mix)
            if (not f or f["nome"] not in faltam or not preco_bom_ok(o, f) or tipo_repetido(o, do_dia + novas, g)
                    or o["tema"] in [x["tema"] for x in novas]):
                continue
        if o["id"] not in ids and aceitavel(o, do_dia + novas, bloqueadas):
            if variado:
                o["faixa"] = f["nome"]
                faltam.remove(f["nome"])
            elif mix:
                o["faixa"] = mix[0]["nome"]
            novas.append(o)
    rodada = agora().strftime("%H:%M")
    for o, hora in zip(novas, horarios_extras(config, len(novas))):
        o.update({"hora": hora, "preco_base": numero(o["preco"]), "status": "ok", "nova": rodada,
                  "conferido": True})
        estado["postados"][o["id"]] = dia.isoformat()
    registro["selecao"].setdefault(g["id"], []).extend(novas)
    print(f"  {g['nome']}: +{len(novas)} novas ofertas")
    return len(novas)


def acrescentar_ml_avulsos(registro: dict, estado: dict, dia, config: dict, grupo_de) -> int:
    """Conferências do dia: links do Mercado Livre colados na planilha que ainda não foram
    postados entram na página como oferta nova (sem esperar a seleção da meia-noite)."""
    try:
        itens = [o for o in ler_ofertas(config) if eh_ml(o) or o.get("auto")]
    except Exception as erro:
        print(f"  ! não consegui ler a planilha para os links do ML: {erro}")
        return 0
    postados = estado["postados"]
    no_dia = {o["id"] for lista in registro["selecao"].values() for o in lista}
    limite = int(config.get("ml_avulsos_por_conferencia", 5))
    novas = {}
    for o in itens:
        if o["id"] in postados or o["id"] in no_dia or o.get("esgotado_ml"):
            continue
        g = grupo_de(o["grupo"])
        if len(novas.get(g["id"], [])) >= limite:
            continue
        novas.setdefault(g["id"], []).append(o)
        no_dia.add(o["id"])
    rodada, total = agora().strftime("%H:%M"), 0
    for gid, lista in novas.items():
        for o, hora in zip(lista, horarios_extras(config, len(lista))):
            o.update({"hora": hora, "preco_base": numero(o["preco"]), "status": "ok", "nova": rodada})
            postados[o["id"]] = dia.isoformat()
        registro["selecao"].setdefault(gid, []).extend(lista)
        total += len(lista)
        print(f"  {gid}: +{len(lista)} colados na planilha (só link)")
    return total


def br(valor) -> str:
    v = numero(valor, None)
    return f"{v:.2f}".replace(".", ",") if v else ""


def atualizar_catalogo(config: dict, estado: dict, avisos: list) -> None:
    """Confere o preço de TODOS os produtos da planilha dos grupos em `catalogo_grupos`
    e grava docs/precos.json, que a aba "Todos" do painel usa."""
    nomes = list(config.get("catalogo_grupos", []))
    if 6 <= agora().hour < 23:  # rodadas do dia (9h, 13h, 18h): também os grupos grandes (fora da meia-noite)
        nomes += list(config.get("catalogo_grupos_dia", config.get("catalogo_grupos_manha", [])))
    grupos = {sem_acento(g) for g in nomes}
    if not grupos or not shopee_configurada():
        return
    try:
        itens = [o for o in ler_ofertas(config) if sem_acento(o["grupo"]) in grupos]
    except Exception as erro:
        avisos.append(f"Não consegui ler a planilha para conferir os preços da aba Todos: {erro}")
        return
    arq = ARQ_PAGINA.parent / "precos.json"
    try:
        guardado = json.loads(arq.read_text(encoding="utf-8")).get("itens", {})
    except (OSError, json.JSONDecodeError):
        guardado = {}
    quando = agora().strftime("%d/%m %H:%M")
    cont = {"ok": 0, "acabou": 0, "sem conferir": 0}
    print(f"Conferindo preços da aba Todos ({len(itens)} produtos)...")
    for o in itens:
        resultado, info = preco_atual(o, estado["item_ids"])
        if resultado == "ok":
            aplicar_preco(o, info)
            guardado[o["link"]] = {"preco": br(o["preco"]), "preco_antigo": br(o["preco_antigo"]),
                                   "status": "ok", "quando": quando, "imagem": o.get("imagem", ""),
                                   "item_id": o.get("item_id", "")}
            cont["ok"] += 1
        elif resultado == "sumiu":
            e = guardado.get(o["link"], {})
            e.update({"status": "acabou", "quando": quando})
            guardado[o["link"]] = e
            cont["acabou"] += 1
        else:
            cont["sem conferir"] += 1  # mantém a última conferência que deu certo
    arq.parent.mkdir(exist_ok=True)
    todos = sorted(set(config.get("catalogo_grupos", [])) | set(config.get("catalogo_grupos_dia", config.get("catalogo_grupos_manha", []))))
    arq.write_text(json.dumps({"atualizado": quando, "grupos": todos,
                               "itens": guardado}, ensure_ascii=False), encoding="utf-8")
    print("  " + ", ".join(f"{k}: {v}" for k, v in cont.items()))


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
    formato = grupo.get("formato", config.get("formato", ""))
    if formato == "cupons" and config.get("link_cupons") and not eh_ml(o):
        return mensagem_cupons_e_link(o, grupo, config)
    topo = f"{grupo.get('emoji', '🔥')} *{o['titulo']}*"
    if o.get("status") == "baixou":
        topo = "🔥 *BAIXOU AINDA MAIS!*\n" + topo
    elif o["origem"] == "banco":
        topo = "🚨 *BAIXOU O PREÇO!*\n" + topo
    linhas = [topo, ""]
    if o.get("preco"):
        if o.get("preco_antigo"):
            linhas.append(f"💰 De ~{reais(o['preco_antigo'])}~ por *{reais(o['preco'])}*")
        else:
            linhas.append(f"💰 Por *{reais(o['preco'])}*")
    if o.get("desconto"):
        linhas.append(f"📉 {o['desconto']}% OFF")
    selo = (o.get("hist") or {}).get("selo")
    if selo:
        linhas.append(selo)
    if o.get("destaque"):
        linhas.append(f"✨ {o['destaque']}")
    if indica_sim(o):
        indica = o["indica"].strip()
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


def mensagem_cupons_e_link(o: dict, grupo: dict, config: dict) -> str:
    """Modelo "cupons" (formato: "cupons" no grupo do config.json):
        *Título*

        💰 *R$ 320,00*
        🛒 Link produto:
        link de afiliado do produto
    (a página de cupons vai só na mensagem fixa da meia-noite)"""
    topo = f"*{o['titulo']}*"
    if o.get("status") == "baixou":
        topo = "🔥 *BAIXOU AINDA MAIS!*\n" + topo
    elif o["origem"] == "banco":
        topo = "🚨 *BAIXOU O PREÇO!*\n" + topo
    linhas = [topo, ""]
    if o.get("preco"):
        if o.get("preco_antigo"):
            linhas.append(f"💰 De ~{reais(o['preco_antigo'])}~ por *{reais(o['preco'])}*")
        else:
            linhas.append(f"💰 *{reais(o['preco'])}*")
    selo = (o.get("hist") or {}).get("selo")
    if selo:
        linhas.append(selo)
    if o.get("cupom"):
        linhas.append(f"🏷️ Cupom: *{o['cupom']}*")
    if indica_sim(o):
        indica = o["indica"].strip()
        padrao = grupo.get("frase_indica", "💖 *Usamos e indicamos!*")
        linhas.append(padrao if sem_acento(indica) in ("sim", "s", "x") else f"💖 {indica}")
    # só o link do produto (sem a página de cupons): a prévia do WhatsApp mostra a foto do produto
    linhas += ["🛒 Link produto:", o["link"]]
    return "\n".join(linhas)


def mensagem_cupons(config: dict, cupons: list, dia: datetime.date) -> str:
    linhas = ["🎟️ *CUPONS DO DIA*", ""]  # sem data: é agendada na véspera para 00:00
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

def chave_cartao(dia, o_id: str) -> str:
    return "c" + hashlib.sha1(f"{dia}|{o_id}".encode()).hexdigest()[:12]


def avisos_do_item(o: dict) -> list:
    saida = []
    st, base = o.get("status"), o.get("preco_base")
    if st == "acabou":
        saida.append(("ruim", "⚠️ ESGOTADO ou fora do ar: NÃO POSTAR. Se já agendou, apague o agendamento."))
    elif st == "subiu":
        saida.append(("ruim", f"⚠️ Preço SUBIU: era {reais(base)}, agora {reais(o.get('preco'))}. "
                              "Melhor não postar (se já agendou, apague)."))
    elif st == "baixou":
        saida.append(("bom", f"🔥 Baixou mais: era {reais(base)}, agora {reais(o.get('preco'))}. "
                             "Mensagem atualizada — se já agendou, troque pela nova."))
    if o.get("nova"):
        saida.append(("novo", f"🆕 Oferta nova (entrou às {o['nova']})"))
    if "conferir" in sem_acento(o.get("observacao")):
        saida.append(("ruim", "⚠️ conferir o link antes de postar"))
    if o.get("faixa"):
        saida.append(("cinza", NOMES_FAIXA.get(o["faixa"], o["faixa"])))
    if o.get("tema"):
        saida.append(("cinza", f"🏷️ {o['tema']}"))
    h = o.get("hist") or {}
    if h.get("selo"):
        saida.append(("bom", f"{h['selo']} (normal: {reais(h['normal'])})"))
    elif h.get("nivel") == "caro":
        saida.append(("cinza", f"💤 Acima do preço normal ({reais(h['normal'])})"))
    elif h.get("nivel") == "normal":
        saida.append(("cinza", f"📊 Preço normal (menor em {h['periodo']} dias: {reais(h['minimo'])})"))
    if eh_ml(o):
        saida.insert(0, ("cinza", "🛒 Mercado Livre"))
    if not o.get("conferido") and o.get("origem") != "api":
        saida.append(("cinza", "preço não conferido no Mercado Livre" if eh_ml(o) else "preço não conferido na Shopee"))
    return saida


def cartao(chave: str, msg: str, hora: str, avisos=(), destaque: bool = False, ruim: bool = False,
           imagem: str = "", link: str = "") -> str:
    av = "".join(f'<p class="av {c}">{html.escape(t)}</p>' for c, t in avisos)
    classes = "card" + (" fixo" if destaque else "") + (" ruim" if ruim else "")
    foto = (f'<a href="{html.escape(link)}" target="_blank"><img class="foto" src="{html.escape(imagem)}" '
            f'loading="lazy" alt=""></a>') if imagem else ""
    quando = "Agendar para <b>%s</b>" % html.escape(hora) if ":" in hora else "Postar <b>%s</b>" % html.escape(hora)
    return f"""
      <div class="{classes}" id="{chave}">
        <div class="hora">⏰ {quando}</div>
        {foto}
        {av}
        <pre>{html.escape(msg)}</pre>
        <div class="acoes">
          <button class="principal" onclick="copiar(this, '{chave}')">Copiar</button>
          <a class="zap" href="https://wa.me/?text={urllib.parse.quote(msg)}" onclick="marcar('{chave}')">Abrir no WhatsApp</a>
        </div>
        <textarea hidden>{html.escape(msg)}</textarea>
      </div>"""


def gerar_pagina(dia: datetime.date, secoes: list, avisos: list, config: dict, registro: dict) -> str:
    titulo_dia = f"{DIAS_SEMANA[dia.weekday()]}, {dia.strftime('%d/%m/%Y')}"
    gerado = agora().strftime("%d/%m às %H:%M")
    conf = registro.get("conferido_em")
    linha_conf = (f"Preços conferidos na Shopee às <b>{html.escape(conf)}</b> "
                  f"(conferências: 00h, 9h, 13h e 18h)") if conf else "Preços ainda não conferidos hoje."
    blocos = []
    for s in secoes:
        g = s["grupo"]
        cartoes = [cartao(f"{dia}-{g['id']}-cupons", s["msg_cupons"], "00:00", destaque=True)]
        itens = sorted(s["itens"], key=lambda o: (bool(o.get("nova")), o.get("hora", "")))
        for o in itens:
            cartoes.append(cartao(chave_cartao(dia, o["id"]), montar_mensagem(o, g, config),
                                  o.get("hora", ""), avisos_do_item(o),
                                  ruim=o.get("status") in ("acabou", "subiu"),
                                  imagem=o.get("imagem", ""), link=o.get("link", "")))
        falta = s["pedidas"] - len([o for o in s["itens"] if not o.get("nova")])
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
  .sub {{ color:#555; margin:0 0 6px; font-size:.9rem; }}
  h2 {{ font-size:1.1rem; margin:24px 0 8px; }}
  h2 small {{ color:#777; font-weight:normal; }}
  .card {{ background:#fff; border-radius:12px; padding:14px; margin-bottom:12px; box-shadow:0 1px 3px #0002; }}
  .card.fixo {{ border:2px solid #f59e0b; }}
  .card.ruim {{ border:2px solid #dc2626; background:#fff5f5; }}
  .card.feito {{ opacity:.45; }}
  .card.feito .principal::after {{ content:" ✓"; }}
  .hora {{ font-size:.95rem; color:#1d4ed8; }}
  .foto {{ display:block; width:120px; height:120px; object-fit:cover; border-radius:8px; margin:8px 0 0; background:#eee; }}
  .av {{ margin:6px 0 0; font-size:.9rem; }}
  .av.ruim {{ color:#b91c1c; font-weight:600; }}
  .av.bom {{ color:#15803d; font-weight:600; }}
  .av.novo {{ color:#7c3aed; font-weight:600; }}
  .av.cinza {{ color:#999; font-size:.8rem; }}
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
<p class="sub">{linha_conf}</p>
<p class="dica">Para agendar: toque em <b>Copiar</b>, cole no grupo, <b>segure o botão de enviar</b> e escolha o horário indicado no cartão. Cartão com borda <b style="color:#b91c1c">vermelha</b> = não postar.</p>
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
    _ML["guardado"] = estado["ml"]
    _ML["ids"] = estado["item_ids"]
    dia = agora().date()
    folga = int(config.get("dias_sem_repetir", 2))
    api = shopee_configurada()
    avisos = []
    registro = estado["dias"].get(dia.isoformat())
    modo = os.environ.get("MODO", "conferencia")
    if (modo == "selecao" and registro and "selecao" in registro
            and os.environ.get("GITHUB_EVENT_NAME") == "schedule"):
        # a execução da meia-noite atrasou e o dia já foi selecionado
        # (ex.: Run workflow manual antes dela): não refaz, só confere
        modo = "conferencia"
        print("Seleção de hoje já existe: a execução agendada só vai conferir.")
    if modo == "selecao" or not registro or "selecao" not in registro:
        modo = "selecao"
    print(f"Ofertas de {dia.strftime('%d/%m/%Y')} — modo: {modo}")

    def tentar(nome, funcao, *args):
        try:
            return funcao(*args)
        except Exception as erro:
            avisos.append(f"Não consegui ler a aba {nome} da planilha: {erro}")
            return []

    def grupo_de(nome: str) -> dict:
        chave = sem_acento(nome) or sem_acento(padrao)
        g = por_nome.get(chave)
        if not g:  # grupo novo escrito na planilha: cria sozinho, com o padrão
            g = {"id": nome.strip(), "nome": nome.strip(), "emoji": "🔥", "ofertas_por_dia": 12}
            grupos.append(g)
            por_nome[chave] = g
        return g

    cupons = tentar("Cupons", ler_cupons, config, dia)
    if not config.get("link_cupons"):
        avisos.append("Falta o link da página de cupons da Shopee (campo link_cupons do config.json).")
    if not api:
        avisos.append("Conferência de preços desligada: faltam as chaves da Shopee (SHOPEE_APP_ID e SHOPEE_SECRET).")
    pedidas = {g["id"]: quantidade_do_dia(config, g, dia) for g in grupos}

    if modo == "selecao":
        planilha = {}
        for o in tentar("Banco", ler_banco, config) + tentar("Ofertas", ler_ofertas, config):
            planilha.setdefault(grupo_de(o["grupo"])["id"], []).append(o)
        pedidas = {g["id"]: quantidade_do_dia(config, g, dia) for g in grupos}
        postados = estado["postados"]
        for k in [k for k, d in postados.items() if d == dia.isoformat()]:
            del postados[k]  # desfaz uma seleção anterior deste mesmo dia
        selecao = {}
        for g in grupos:
            da_api = ofertas_da_shopee(g) if (api and g.get("shopee")) else []
            plan = planilha.get(g["id"], [])
            if not plan and not da_api:
                continue  # grupo ainda sem produtos: não aparece
            selecao[g["id"]] = selecionar_grupo(g, plan, da_api, estado, dia, pedidas[g["id"]],
                                                int(g.get("dias_sem_repetir", folga)), api, config)
        registro = {"selecao": selecao, "feita_em": agora().strftime("%H:%M")}
        if api:
            registro["conferido_em"] = agora().strftime("%H:%M")
        estado["dias"][dia.isoformat()] = registro
    else:
        for gid in registro["selecao"]:
            grupo_de(gid)
        if api:
            print("Conferindo preços das ofertas do dia...")
            c = conferir_dia(registro, estado)
            print("  " + ", ".join(f"{k}: {v}" for k, v in c.items()))
            print("Buscando ofertas novas...")
            for g in grupos:
                if g["id"] in registro["selecao"]:
                    acrescentar_novas(g, registro, estado, dia, int(g.get("dias_sem_repetir", folga)),
                                      int(g.get("extras_por_conferencia", config.get("extras_por_conferencia", 3))),
                                      config)
            registro["conferido_em"] = agora().strftime("%H:%M")
        print("Links novos colados na planilha (Mercado Livre e Shopee só com link)...")
        acrescentar_ml_avulsos(registro, estado, dia, config, grupo_de)

    # limpeza: guarda só os últimos dias de seleção e 90 dias de histórico
    for d in sorted(estado["dias"])[:-3]:
        del estado["dias"][d]
    corte = (dia - datetime.timedelta(days=90)).isoformat()
    estado["postados"] = {k: d for k, d in estado["postados"].items() if d >= corte}

    secoes = []
    msg_cupons = mensagem_cupons(config, cupons, dia)
    for g in grupos:
        itens = registro["selecao"].get(g["id"])
        if not itens:
            continue
        secoes.append({"grupo": g, "msg_cupons": msg_cupons, "pedidas": pedidas.get(g["id"], 12), "itens": itens})

    atualizar_catalogo(config, estado, avisos)
    if _ML["falhas"]:
        avisos.append(f"Não consegui abrir {len(set(_ML['falhas']))} link(s) do Mercado Livre. Se for link novo, "
                      "preencha título e preço na planilha; se continuar, me avise.")
    ARQ_PAGINA.parent.mkdir(exist_ok=True)
    ARQ_PAGINA.write_text(gerar_pagina(dia, secoes, avisos, config, registro), encoding="utf-8")
    salvar_estado(estado)
    salvar_historico()
    for a in avisos:
        print("AVISO:", a)
    print(f"Página gerada em {ARQ_PAGINA}")


if __name__ == "__main__":
    main()
