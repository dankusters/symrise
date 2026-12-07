"""Monta um deck PowerPoint por "pack" definido em `ppts/packs.xlsx`
(aba "Planilha1"): cada linha da planilha e um passo (bloco de
indicador normal, Price/Unit ou uma aba "Adicoes de X"), agrupadas por
"Pack Name" - todas as linhas do mesmo pack viram UM .pptx so, na
ordem das linhas da planilha, salvo em `ppts/<Pack Name>.pptx`.

Mesma ideia de `sequencia.py` (STEPS no codigo), so que a sequencia
mora numa planilha em vez de uma lista Python - pensado pra nao
precisar editar codigo pra montar/ajustar um pack, so a planilha.
Colunas da planilha (cabecalho na linha 1):

    Pack Name       agrupa as linhas - todas com o mesmo nome viram
                    UM arquivo, na ordem das linhas
    Região          Total Brazil | Southeast | Midwest | South |
                    North+Northeast | Regions
    Breakdown By    Segment | Manufacturer | Brand | Sub | SKU |
                    Sub-Sku | BodySplash | (Packaging Type/Content) -
                    vazio = Segment (ignorado quando Região=Regions)
    Top N           10 | 20 | 30 (Sub/SKU/Sub-Sku) ou 5 | 6 | 10
                    (Manufacturer) - vazio = 6
    Segment         Total | Female | Male | Children | Unisex
    Manufacturer / Brand / SubBrand / SKU / Sub-Sku
                    "Total" ou o nome exato da planilha fonte
                    (ex.: "Boticário")
    Is Body Splash  Total | Yes | No (so confiavel com Breakdown By
                    em Sub/SKU/Sub-Sku)
    Indicador       Volume | Units (millions) | Revenue |
                    Buyers (millions) | Penetration Rate |
                    Volume per Buyer | Frequency Rate |
                    Average Price per Liter | Price/Unit |
                    Units Added 2024→2025 | Revenue Added 2024→2025
    Only            (opcional, so Price/Unit) categorias a manter,
                    separadas por virgula (ex.: "Male, Female" ou
                    "North+Northeast") - vazio = todos os waterfalls

Aba opcional "Summary" (colunas Pack Name | Title | Text): se o pack
tiver uma linha la, o deck abre com um slide de resumo. No Text, cada
`{linha:Categoria}` vira a variacao % ADDITIONS_YEAR0 -> ADDITIONS_YEAR1
(ex.: "+6.8%") do indicador daquela linha da aba de passos, na
categoria pedida (rotulo em ingles, como no grafico) - `linha` e o
numero da linha na planilha (cabecalho = 1). `{linha:Total}` soma as
categorias (so pra indicador aditivo). Texto final limitado a
_SUMMARY_MAX_CHARS caracteres.

    Pack Name   N+NE
    Title       Summary - Revenue 2025 vs 2024
    Text        Brazil {2:Total}, N+NE {2:North+Northeast} ...

Reusa exatamente as mesmas funcoes que a tela usa pra montar cada
bloco (`app._build_blocks`/`_build_price_unit_rows`/
`_additions_tab_result`), entao os numeros batem por construcao - e as
mesmas travas de combinacao invalida da tela/`sequencia.py` (Segmento
obrigatorio em certas quebras, Embalagem so com Região, Is Body Splash
so com certas quebras): uma linha invalida recusa com o motivo em vez
de gerar um numero errado com cara de certo.

Rodar:
    uv run python packs.py "NNE+Female"
"""

from __future__ import annotations

import argparse
import difflib
import re
import time

import pandas as pd

import app as dash_app
from app import (
    ADDITIONS_TABS,
    ADDITIONS_YEAR0,
    ADDITIONS_YEAR1,
    BODY_SPLASH_BREAKDOWN_KEY,
    BODY_SPLASH_BREAKDOWNS,
    EMBALAGEM_BREAKDOWNS,
    INDICATORS,
    PRICE_UNIT_TAB_LABEL,
    REGIAO_VIEWS,
    REGIOES_TAB_KEY,
    SEGMENT_REQUIRED_BREAKDOWNS,
    SEGMENTOS,
    _additions_tab_result,
    _build_blocks,
    _build_price_unit_rows,
)
from export_pptx import (
    add_additions_slide,
    add_chart_slides,
    add_price_unit_slide,
    add_summary_slide,
    new_presentation,
)
from insights import generate_insight
from translations import translate

_PACKS_PATH = "ppts/packs.xlsx"
_PACKS_SHEET = "Planilha1"
_SUMMARY_SHEET = "Summary"
_SUMMARY_MAX_CHARS = 500
_SUMMARY_PLACEHOLDER = re.compile(r"\{(\d+):([^}]+)\}")

# rotulo em ingles (como vem da planilha packs.xlsx, escrita por quem
# usa a tela) -> valor cru (PT, como o resto do app usa internamente)
_REGIAO_LOOKUP = {translate(cod): cod for cod in REGIAO_VIEWS}
_REGIAO_LOOKUP[REGIOES_TAB_KEY] = REGIOES_TAB_KEY

_SEGMENTO_LOOKUP = {translate(s): s for s in SEGMENTOS}
_SEGMENTO_LOOKUP["Total"] = "Total"

_BODY_SPLASH_LOOKUP = {"Total": "Total", translate("Sim"): "Sim", translate("Não"): "Não"}

# "Breakdown By" nao passa pelo dicionario de traducao (translations.py -
# esses sao os VALUES internos do dropdown "Quebra por", nao rotulos de
# categoria/dimensao vindos da planilha fonte) - mapeamento proprio,
# case-insensitive, aceitando tanto o rotulo cheio da tela quanto a
# abreviacao usada em packs.xlsx (ex.: "Sub" pra Sub-brand)
_BREAKDOWN_LOOKUP = {
    "": "segmento",
    "segment": "segmento",
    "manufacturer": "fabricante",
    "brand": "marca",
    "sub": "submarca",
    "subbrand": "submarca",
    "sub-brand": "submarca",
    "sku": "variante",
    "subsku": "subvariante",
    "sub-sku": "subvariante",
    "bodysplash": BODY_SPLASH_BREAKDOWN_KEY,
    "body splash": BODY_SPLASH_BREAKDOWN_KEY,
    "packagingtype": "embalagem_tipo",
    "packaging (type)": "embalagem_tipo",
    "packagingcontent": "embalagem_conteudo",
    "packaging (content)": "embalagem_conteudo",
}

# "Indicador" cobre 3 familias de slide diferentes (ver _resolve_indicador):
# os 8 blocos normais (INDICATORS), a aba Price/Unit (PRICE_UNIT_TAB_LABEL,
# sem chave em INDICATOR_BLOCKS - um waterfall por categoria) e as abas
# "Adicoes de X" (ADDITIONS_TABS, tab_label ja no formato exportado por
# app.py, com a seta "→")
_INDICATOR_LOOKUP = {cfg["label"]: key for key, cfg in INDICATORS.items()}
_ADDITIONS_LOOKUP = {cfg["tab_label"]: cfg for cfg in ADDITIONS_TABS}


def _clean(value, default="Total") -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return default
    return str(value).strip()


def _lookup(mapping: dict, raw, field: str, where: str):
    key = _clean(raw, default="")
    if key in mapping:
        return mapping[key]
    raise SystemExit(f"{where}: {field} {raw!r} não reconhecido (esperado um de {sorted(mapping)})")


# nomes aceitos em cada coluna de filtro - as mesmas listas que os
# dropdowns da tela oferecem (ja com as extensoes de ExtendCategory);
# um nome fora delas nao casa com nada na base e o bloco quebraria no
# meio da geracao (ou sairia vazio) em vez de recusar a linha
_NAME_OPTIONS = {
    "Manufacturer": dash_app.FABRICANTE_FILTER_OPTIONS,
    "Brand": ["Total"] + dash_app.ALL_MARCAS,
    "SubBrand": ["Total"] + dash_app.ALL_SUBMARCAS,
    "SKU": ["Total"] + dash_app.ALL_VARIANTES,
    "Sub-Sku": ["Total"] + dash_app.ALL_SUBVARIANTES,
}


def _check_name(raw, field: str, where: str) -> str:
    name = _clean(raw)
    options = _NAME_OPTIONS[field]
    if name in options:
        return name
    by_lower = {o.lower(): o for o in options}
    parecidos = [by_lower[m] for m in difflib.get_close_matches(name.lower(), list(by_lower), n=4, cutoff=0.5)]
    raise SystemExit(f"{where}: {field} {raw!r} não existe na base (parecidos: {parecidos or 'nenhum'})")


def _resolve_indicador(raw, where: str):
    """(kind, indicador) - kind e 'indicador' (bloco normal, `indicador`
    e a chave em INDICATORS), 'price_unit' (`indicador` None) ou
    'additions' (`indicador` e o dict de ADDITIONS_TABS)."""
    label = _clean(raw, default="")
    if label in _INDICATOR_LOOKUP:
        return "indicador", _INDICATOR_LOOKUP[label]
    if label == PRICE_UNIT_TAB_LABEL:
        return "price_unit", None
    if label in _ADDITIONS_LOOKUP:
        return "additions", _ADDITIONS_LOOKUP[label]
    opcoes = sorted(_INDICATOR_LOOKUP) + [PRICE_UNIT_TAB_LABEL] + sorted(_ADDITIONS_LOOKUP)
    raise SystemExit(f"{where}: Indicador {raw!r} não reconhecido (esperado um de {opcoes})")


def _resolve_row(row_number: int, row: "pd.Series") -> dict:
    """Aplica os lookups/defaults numa linha da planilha e recusa
    combinacoes que a tela nao deixaria montar - mesmas travas de
    `sequencia._validate` (aqui reaplicadas pras 3 familias de slide,
    ja que as regras de Segmento/Embalagem/Body Splash sao sobre
    quebra+filtros, nao sobre qual indicador esta sendo exportado)."""
    where = f"linha {row_number} de {_PACKS_PATH}"

    regiao = _lookup(_REGIAO_LOOKUP, row["Região"], "Região", where)
    breakdown_raw = _clean(row["Breakdown By"], default="")
    quebra = _lookup(_BREAKDOWN_LOOKUP, breakdown_raw.lower(), "Breakdown By", where)
    segmento = _lookup(_SEGMENTO_LOOKUP, row["Segment"], "Segment", where)
    body_splash = _lookup(_BODY_SPLASH_LOOKUP, row["Is Body Splash"], "Is Body Splash", where)
    kind, indicador = _resolve_indicador(row["Indicador"], where)

    only_raw = _clean(row.get("Only"), default="")
    only = {o.strip() for o in only_raw.split(",") if o.strip()}
    if only and kind != "price_unit":
        raise SystemExit(f"{where}: Only so vale pra Indicador {PRICE_UNIT_TAB_LABEL!r}, veio {row['Indicador']!r}.")

    top_n_raw = row["Top N"]
    top_n = int(top_n_raw) if not pd.isna(top_n_raw) else 6

    s = dict(
        kind=kind,
        indicador=indicador,
        regiao=regiao,
        quebra=quebra,
        segmento=segmento,
        fabricante=_check_name(row["Manufacturer"], "Manufacturer", where),
        marca=_check_name(row["Brand"], "Brand", where),
        submarca=_check_name(row["SubBrand"], "SubBrand", where),
        variante=_check_name(row["SKU"], "SKU", where),
        subvariante=_check_name(row["Sub-Sku"], "Sub-Sku", where),
        top_n=top_n,
        body_splash=body_splash,
        fabricante_outros=True,
        only=only,
    )

    is_regioes = s["regiao"] == REGIOES_TAB_KEY
    deep = any(s[k] != "Total" for k in ("submarca", "variante", "subvariante"))
    if is_regioes:
        if deep and s["segmento"] == "Total":
            raise SystemExit(
                f"{where}: filtro em SubBrand/SKU/Sub-Sku na Região 'Regions' exige Segment "
                f"real (nao 'Total') - a classificacao nao existe em Segment='Total'."
            )
    else:
        if s["quebra"] in SEGMENT_REQUIRED_BREAKDOWNS and s["segmento"] == "Total":
            raise SystemExit(
                f"{where}: Breakdown By {breakdown_raw!r} exige Segment real (nao 'Total') - "
                f"a planilha fonte so detalha esse nivel dentro de um segmento."
            )
        if s["quebra"] in EMBALAGEM_BREAKDOWNS and s["segmento"] != "Total":
            raise SystemExit(f"{where}: Breakdown By {breakdown_raw!r} (Packaging) so combina com Segment='Total'.")
        # a tela trava Segmento em "Total" quando ele proprio e a quebra
        # (ver app.update_segmento_and_bodysplash); sem esta trava o
        # filtro seria ignorado em silencio e o bloco sairia com todos os
        # segmentos mesmo pedindo um so
        if s["quebra"] == "segmento" and s["segmento"] != "Total":
            raise SystemExit(
                f"{where}: Breakdown By 'Segment' so combina com Segment='Total' - "
                f"a quebra ja mostra cada segmento; veio Segment={row['Segment']!r}."
            )

    if s["body_splash"] != "Total" and s["quebra"] not in BODY_SPLASH_BREAKDOWNS:
        raise SystemExit(
            f"{where}: Is Body Splash so e confiavel com Breakdown By em "
            f"{list(BODY_SPLASH_BREAKDOWNS)}, veio {breakdown_raw!r}."
        )

    return s


def _step_label(s: dict) -> str:
    if s["kind"] == "indicador":
        indicador_label = INDICATORS[s["indicador"]]["label"]
    elif s["kind"] == "price_unit":
        indicador_label = PRICE_UNIT_TAB_LABEL
    else:
        indicador_label = s["indicador"]["tab_label"]
    return f"{translate(s['regiao'])} / {s['quebra']} / {indicador_label}"


def _add_step_slides(prs, step: dict) -> int:
    """Acrescenta os slides de UM passo (linha da planilha) a `prs`,
    despachando pro builder certo conforme `step['kind']`. Retorna
    quantos slides foram adicionados (pro manifesto - Price/Unit pode
    render varios, um por categoria, ver `_build_price_unit_rows`)."""
    antes = len(prs.slides)

    if step["kind"] == "indicador":
        blocks = _build_blocks(
            step["quebra"], step["regiao"], step["segmento"], step["fabricante"], step["marca"],
            step["submarca"], step["variante"], step["subvariante"], step["top_n"], step["body_splash"],
            fabricante_outros=step["fabricante_outros"],
        )
        b = blocks[step["indicador"]]
        insight = generate_insight(
            dash_app.df, indicator=step["indicador"], dimension=b["dim_col"], categories=b["categories"],
            filters=b["filters"], value_scale=1.0, value_decimals=b["value_decimals"],
            unit_label=b["insight_unit_label"], additive=b["cfg"]["additive"],
            values_override=b["values"], totals_override=b["true_totals"],
        )
        add_chart_slides(
            prs, b["fig"], b["categories"], b["values"], b["cfg"]["additive"],
            b["value_decimals"], b["true_totals"], highlight_text=insight,
        )

    elif step["kind"] == "price_unit":
        rows = _build_price_unit_rows(
            step["quebra"], step["regiao"], step["segmento"], step["fabricante"], step["marca"],
            step["submarca"], step["variante"], step["subvariante"], step["top_n"], step["body_splash"],
            fabricante_outros=step["fabricante_outros"],
        )
        if step["only"]:
            faltando = step["only"] - {translate(row["cat"]) for row in rows}
            if faltando:
                raise SystemExit(f"{_step_label(step)}: Only {sorted(faltando)} não está entre as categorias do Price/Unit.")
            rows = [row for row in rows if translate(row["cat"]) in step["only"]]
        for row in rows:
            add_price_unit_slide(prs, row["fig"], row["insight"])

    else:  # "additions"
        cfg = step["indicador"]
        fig, _table, insight, names, deltas, indicator_cfg = _additions_tab_result(
            cfg, step["quebra"], step["regiao"], step["segmento"], step["fabricante"], step["marca"],
            step["submarca"], step["variante"], step["subvariante"], step["top_n"], step["body_splash"],
            ["incluir"] if step["fabricante_outros"] else [],
        )
        add_additions_slide(
            prs, fig, names, deltas, indicator_cfg["value_decimals"],
            ADDITIONS_YEAR0, ADDITIONS_YEAR1, highlight_text=insight,
        )

    return len(prs.slides) - antes


def _growth_text(step: dict, categoria: str, where: str) -> str:
    """Variacao % ADDITIONS_YEAR0 -> ADDITIONS_YEAR1 de `categoria`
    (rotulo em ingles) no bloco do passo `step`, formatada "+6.8%"."""
    if step["kind"] != "indicador":
        raise SystemExit(f"{where}: so da pra resumir linha de indicador normal (não Price/Unit/Adições).")
    b = _build_blocks(
        step["quebra"], step["regiao"], step["segmento"], step["fabricante"], step["marca"],
        step["submarca"], step["variante"], step["subvariante"], step["top_n"], step["body_splash"],
        fabricante_outros=step["fabricante_outros"],
    )[step["indicador"]]
    if categoria == "Total":
        if not b["cfg"]["additive"]:
            raise SystemExit(f"{where}: 'Total' so vale pra indicador aditivo.")
        v0 = sum(b["values"][c][ADDITIONS_YEAR0] for c in b["categories"])
        v1 = sum(b["values"][c][ADDITIONS_YEAR1] for c in b["categories"])
    else:
        por_rotulo = {translate(c): c for c in b["categories"]}
        if categoria not in por_rotulo:
            raise SystemExit(f"{where}: categoria {categoria!r} não está no gráfico (tem {sorted(por_rotulo)}).")
        valores = b["values"][por_rotulo[categoria]]
        v0, v1 = valores[ADDITIONS_YEAR0], valores[ADDITIONS_YEAR1]
    if not v0:
        raise SystemExit(f"{where}: {categoria!r} é zero em {ADDITIONS_YEAR0}, variação indefinida.")
    return f"{(v1 / v0 - 1) * 100:+.1f}%"


def _summary(pack_name: str, packs_path: str, steps_by_line: dict[int, dict]) -> tuple[str, str] | None:
    """(titulo, texto) do slide de resumo do pack (aba Summary), com os
    `{linha:Categoria}` ja trocados pela variacao - ou None se o pack
    nao tem resumo (ou a planilha nem tem a aba)."""
    sheets = pd.read_excel(packs_path, sheet_name=None)
    if _SUMMARY_SHEET not in sheets:
        return None
    df = sheets[_SUMMARY_SHEET]
    df = df[df["Pack Name"] == pack_name]
    if df.empty:
        return None
    row = df.iloc[0]
    where = f"aba {_SUMMARY_SHEET} de {packs_path}"

    def troca(m: re.Match) -> str:
        linha, categoria = int(m.group(1)), m.group(2).strip()
        if linha not in steps_by_line:
            raise SystemExit(f"{where}: linha {linha} não é um passo do pack {pack_name!r}.")
        return _growth_text(steps_by_line[linha], categoria, f"{where}, {{{linha}:{categoria}}}")

    text = _SUMMARY_PLACEHOLDER.sub(troca, _clean(row["Text"], default=""))
    if len(text) > _SUMMARY_MAX_CHARS:
        raise SystemExit(f"{where}: resumo com {len(text)} caracteres (máx. {_SUMMARY_MAX_CHARS}).")
    return _clean(row.get("Title"), default="Summary"), text


def build_pack(pack_name: str, packs_path: str = _PACKS_PATH) -> str:
    df = pd.read_excel(packs_path, sheet_name=_PACKS_SHEET)
    df = df[df["Pack Name"].notna()]
    pack_df = df[df["Pack Name"] == pack_name]
    if pack_df.empty:
        disponiveis = sorted(df["Pack Name"].unique())
        raise SystemExit(f"Pack {pack_name!r} não encontrado em {packs_path}. Disponíveis: {disponiveis}")

    # numero da linha na planilha (cabecalho = linha 1, 1a linha de
    # dados = linha 2) - pro erro de validacao apontar onde corrigir
    steps_by_line = {idx + 2: _resolve_row(idx + 2, row) for idx, row in pack_df.iterrows()}
    steps = list(steps_by_line.values())

    prs = new_presentation()
    summary = _summary(pack_name, packs_path, steps_by_line)
    if summary:
        add_summary_slide(prs, *summary)
        print(f"Resumo ({len(summary[1])} caracteres): {summary[1]}\n")
    manifesto: list[tuple[int, str, int]] = []
    for i, s in enumerate(steps, start=1):
        rotulo = _step_label(s)
        t0 = time.monotonic()
        print(f"[{i}/{len(steps)}] {rotulo} ...", end="", flush=True)
        antes = len(prs.slides)
        n = _add_step_slides(prs, s)
        manifesto.append((antes + 1, rotulo, n))
        print(f" {n} slide(s) ({time.monotonic() - t0:.1f}s)")

    out_path = f"ppts/{pack_name}.pptx"
    prs.save(out_path)

    print(f"\n{len(prs.slides)} slides -> {out_path}\n")
    print("Slides  Passo")
    for num, rotulo, n in manifesto:
        rng = f"{num}" if n <= 1 else f"{num}-{num + n - 1}"
        print(f"{rng:>7}  {rotulo}")

    return out_path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pack", help='Nome do pack (coluna "Pack Name" de ppts/packs.xlsx)')
    ap.add_argument("--packs-file", default=_PACKS_PATH, help=f"caminho da planilha de packs (padrão: {_PACKS_PATH})")
    args = ap.parse_args()
    build_pack(args.pack, args.packs_file)


if __name__ == "__main__":
    main()
