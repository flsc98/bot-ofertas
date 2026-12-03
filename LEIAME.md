# Bot de Ofertas — passo a passo

Todo dia às 7h o bot escolhe as ofertas de cada nicho e monta uma página no seu celular.
Cada oferta tem um botão **"Enviar no WhatsApp"**: você toca, escolhe o grupo e envia.
A oferta enviada fica apagadinha na página, para você não mandar duas vezes.

Tudo grátis: Google Planilhas + GitHub.

---

## Parte 1 — A planilha de ofertas (10 min)

1. Abra o **Google Planilhas** e crie uma planilha chamada `Ofertas Unhas`.
2. Na primeira linha, escreva exatamente estes títulos (um por coluna, de A a F):

   `link` · `titulo` · `preco` · `preco_antigo` · `cupom` · `observacao`

3. Para cada produto, gere o link de afiliado no painel da Shopee e preencha uma linha:
   - **link**: o link de afiliado (ex.: `https://s.shopee.com.br/xxxx`)
   - **titulo**: nome curto e chamativo (ex.: `Cabine LED UV 48W`)
   - **preco**: preço atual (ex.: `49,90`)
   - **preco_antigo**: preço "de" (opcional; o bot calcula o % de desconto)
   - **cupom** e **observacao**: opcionais (ex.: `Seca gel em 30s`)
4. Publique a planilha: **Arquivo → Compartilhar → Publicar na Web** → escolha a aba →
   formato **Valores separados por vírgula (.csv)** → **Publicar**. Copie o link.

O bot posta as linhas na ordem, sem repetir. Com 4 ofertas por dia, 30 linhas duram uma semana.
Quando acabarem, a página avisa.

## Parte 2 — Colocar o bot no GitHub (20 min, só uma vez)

1. Entre em **github.com** → **New repository** → nome `bot-ofertas` → marque **Public** → **Create**.
   (Precisa ser público para a página ficar grátis. Só aparecem ofertas lá, nada pessoal.)
2. **Add file → Upload files** e arraste: `bot.py`, `config.json`, `LEIAME.md` e as pastas
   `docs` e `planilhas`. Clique em **Commit changes**.
3. A pasta `.github` costuma sumir no upload, então crie o arquivo dela na mão:
   **Add file → Create new file** → no nome, digite `.github/workflows/ofertas.yml` →
   cole o conteúdo do arquivo `ofertas.yml` → **Commit changes**.
4. Abra o `config.json` no GitHub (ícone de lápis) e troque `planilhas/unhas.csv`
   pelo link da Parte 1, entre aspas. **Commit changes**.
5. **Settings → Pages** → em *Branch*, escolha `main` e a pasta `/docs` → **Save**.
6. **Actions** → se pedir, clique para habilitar → **Ofertas do dia** → **Run workflow**.
   Espere uns 2 minutos até ficar verde ✅.
7. Abra no celular `https://SEU-USUARIO.github.io/bot-ofertas/` e use
   **Adicionar à tela inicial**. Pronto, virou um "app".

> Se o passo 6 der erro vermelho falando de permissão: **Settings → Actions → General →
> Workflow permissions → Read and write permissions → Save**, e rode de novo.

## Parte 3 — Sua rotina (3 a 5 min por dia)

1. Abra o atalho no celular.
2. Toque em **Enviar no WhatsApp** → escolha o grupo → envie. Repita para cada oferta.
   Dica: mande 2 no almoço e 2 à noite, que é quando o povo mais compra.
3. Uma vez por semana, cole novos produtos na planilha (10 a 15 min).

## Quando a API da Shopee for aprovada

**Settings → Secrets and variables → Actions → New repository secret**, e crie dois:
- `SHOPEE_APP_ID` = seu App ID
- `SHOPEE_SECRET` = seu Secret

A partir daí o bot busca sozinho produtos com boa avaliação, desconto e vendas
(regras em `config.json`, no bloco `shopee`). A planilha continua funcionando junto,
para os produtos que você quiser escolher na mão. **Nunca** coloque o Secret dentro
dos arquivos, só nesse lugar dos Secrets.

## Criar outro nicho

No `config.json`, copie o bloco do nicho `unhas` inteiro, cole depois dele (separando com
vírgula) e troque `id`, `nome`, `emoji`, `planilha` e as `palavras_chave`.
A página passa a mostrar uma seção para cada nicho.
