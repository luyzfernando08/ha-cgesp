"""Radar ampliado (RainViewer) e a previsão que continua além das bordas da
imagem do CGE.

Fixtures reais de 2/12/2026, com chuva entrando na capital pelo oeste a
~58 km/h:
- rainviewer_0940_*.png e rainviewer_1010_*.png: blocos do RainViewer das
  09:40 e 10:10 (hora de Brasília), linhas 72 e 73 do zoom 7;
- radar_borda_oeste_1015.jpg: a imagem do CGE das 10:15, com a chuva na borda
  oeste e mais chuva do lado de fora.

As previsões dos testes "reais" foram conferidas com as imagens do CGE
publicadas depois (ver cada teste).
"""
import io
import json
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from custom_components.cgesp.cge_radar import (
    FONTE_CGE,
    FONTE_RAINVIEWER,
    FORTE,
    FRACA,
    MODERADA,
    MUITO_FORTE,
    SEM_CHUVA,
    LeituraRadar,
    Movimento,
    confianca_da_previsao,
    ler_radar,
)
from custom_components.cgesp.cge_rainviewer import (
    LINHAS_BLOCO,
    URL_MAPAS,
    LeituraAmpliada,
    RadarAmpliado,
    RainViewerErro,
    _posicao,
    dbz_da_cor,
    ler_blocos,
    ler_quadros,
    medir_movimento_ampliado,
    nivel_do_dbz,
)

from .conftest import SiteCge, blocos_rainviewer, bloco_rainviewer_vazio

QUADRO_0940 = datetime(2026, 12, 2, 12, 40, tzinfo=UTC)
QUADRO_1010 = datetime(2026, 12, 2, 13, 10, tzinfo=UTC)
# Publicada às 10:24; o título diz 10:15. "Agora" é 10:26.
PUBLICADA = datetime(2026, 12, 2, 13, 24, tzinfo=UTC)
AGORA = datetime(2026, 12, 2, 13, 26, tzinfo=UTC)

PARELHEIROS = (-23.83, -46.73)
MARSILAC = (-23.95, -46.70)
CIDADE_TIRADENTES = (-23.58, -46.40)
EMBU_BORDA = (-23.70, -46.84)  # chovendo, na borda oeste
OESTE_DA_CAPITAL = (-23.55, -46.95)  # fora da imagem do CGE, chuva forte às 10:10
RIO = (-22.90, -43.20)  # fora da imagem ampliada


def _ampliada(nome: str, horario: datetime) -> LeituraAmpliada:
    blocos = blocos_rainviewer(nome)
    return ler_blocos([blocos[linha] for linha in LINHAS_BLOCO], horario)


@pytest.fixture(scope="module")
def anterior() -> LeituraAmpliada:
    return _ampliada("0940", QUADRO_0940)


@pytest.fixture(scope="module")
def ampliada(anterior: LeituraAmpliada) -> LeituraAmpliada:
    leitura = _ampliada("1010", QUADRO_1010)
    leitura.movimento = medir_movimento_ampliado(anterior, leitura)
    return leitura


@pytest.fixture
def borda(ampliada: LeituraAmpliada) -> LeituraRadar:
    """A imagem do CGE das 10:15, com o movimento medido no RainViewer."""
    leitura = ler_radar(SiteCge.fixture("radar_borda_oeste_1015.jpg"), PUBLICADA)
    leitura.movimento = ampliada.movimento
    return leitura


# ------------------------------------------------------------------ cores


def test_cores_da_paleta() -> None:
    assert dbz_da_cor((206, 192, 135, 150)) == 10  # bege translúcido: garoa
    assert dbz_da_cor((54, 186, 229, 255)) == 18
    assert dbz_da_cor((255, 238, 0, 255)) == 35
    assert dbz_da_cor((0, 0, 0, 0)) is None
    # Cor fora da tabela: a mais parecida.
    assert dbz_da_cor((255, 236, 2, 255)) == 35


@pytest.mark.parametrize(
    ("dbz", "nivel"),
    [(None, SEM_CHUVA), (10, SEM_CHUVA), (19, SEM_CHUVA), (20, FRACA), (29, FRACA),
     (30, MODERADA), (40, FORTE), (50, MUITO_FORTE), (65, MUITO_FORTE)],
)
def test_nivel_do_dbz(dbz, nivel) -> None:
    assert nivel_do_dbz(dbz) == nivel


# ------------------------------------------------------------------ leitura


def test_le_os_blocos(ampliada: LeituraAmpliada) -> None:
    # Dois blocos de 512 px, um embaixo do outro, em células de ~1,1 km.
    assert (ampliada.colunas, ampliada.linhas) == (256, 512)
    assert ampliada.tem_chuva
    assert 0.01 < ampliada.area_com_chuva() < 0.1
    assert ampliada.nivel_em(*OESTE_DA_CAPITAL) == MODERADA
    assert ampliada.nivel_em(*RIO) is None


def test_chuva_perto(ampliada: LeituraAmpliada) -> None:
    assert ampliada.tem_chuva_perto(-23.6, -46.6, 100)
    assert not ampliada.tem_chuva_perto(-21.9, -45.2, 10)


def _png(tamanho: int) -> bytes:
    saida = io.BytesIO()
    Image.new("RGBA", (tamanho, tamanho), (0, 0, 0, 0)).save(saida, format="PNG")
    return saida.getvalue()


def test_bloco_invalido() -> None:
    with pytest.raises(RainViewerErro, match="não formam uma imagem"):
        ler_blocos([b"<html>erro</html>", _png(512)], QUADRO_1010)
    # O aviso "Zoom Level Not Supported" tem 256 px.
    with pytest.raises(RainViewerErro, match="bloco de"):
        ler_blocos([_png(256), _png(512)], QUADRO_1010)
    with pytest.raises(RainViewerErro, match="blocos"):
        ler_blocos([_png(512)], QUADRO_1010)


def test_lista_de_quadros() -> None:
    conteudo = json.dumps(
        {
            "host": "https://tilecache.rainviewer.com",
            "radar": {
                "past": [
                    {"time": int(QUADRO_1010.timestamp()), "path": "/v2/radar/b"},
                    {"time": int(QUADRO_0940.timestamp()), "path": "/v2/radar/a"},
                ]
            },
        }
    ).encode()

    host, quadros = ler_quadros(conteudo)

    assert host == "https://tilecache.rainviewer.com"
    assert [q.horario for q in quadros] == [QUADRO_0940, QUADRO_1010]  # em ordem
    assert quadros[-1].caminho == "/v2/radar/b"


@pytest.mark.parametrize(
    "conteudo",
    [b"<html>", b"{}", b'{"host": "h", "radar": {"past": []}}', b'{"host": 1, "radar": {"past": [{"time": 1, "path": "/a"}]}}'],
)
def test_lista_de_quadros_invalida(conteudo) -> None:
    with pytest.raises(RainViewerErro):
        ler_quadros(conteudo)


# ------------------------------------------------------------------ movimento


def test_movimento_real(ampliada: LeituraAmpliada) -> None:
    movimento = ampliada.movimento

    assert movimento.fonte == FONTE_RAINVIEWER
    assert movimento.minutos == 30
    assert movimento.vindo_de == "oeste"
    assert movimento.velocidade_kmh == pytest.approx(58, abs=6)
    assert movimento.confianca > 0.8


def test_movimento_precisa_de_30_minutos_e_chuva(anterior, ampliada) -> None:
    dez_minutos = LeituraAmpliada(
        QUADRO_0940 + timedelta(minutes=10), ampliada.celulas, ampliada.colunas, ampliada.linhas
    )
    assert medir_movimento_ampliado(anterior, dez_minutos) is None
    seca = LeituraAmpliada(QUADRO_1010, bytes(len(ampliada.celulas)), 256, 512)
    assert medir_movimento_ampliado(anterior, seca) is None


# ------------------------------------------------------------------ previsão real


def test_chuva_de_fora_da_imagem_chegando(borda: LeituraRadar, ampliada) -> None:
    """Parelheiros às 10:26: a chuva que vai chegar ainda está a oeste, fora
    da imagem do CGE. Pelas imagens seguintes do CGE, começou às 10:45."""
    # Só com o CGE: o olhar para trás sai da imagem em 2 minutos.
    assert borda.chegada_da_chuva(*PARELHEIROS, agora=AGORA) is None
    assert borda.alcance_da_previsao(*PARELHEIROS, agora=AGORA) == 2

    borda.ampliada = ampliada
    chegada = borda.chegada_da_chuva(*PARELHEIROS, agora=AGORA)

    assert chegada.minutos == pytest.approx(20, abs=3)  # 10:46
    assert chegada.fonte == FONTE_RAINVIEWER
    assert chegada.confianca == "media"
    assert borda.alcance_da_previsao(*PARELHEIROS, agora=AGORA) == 60


def test_chuva_mais_longe(borda: LeituraRadar, ampliada) -> None:
    # Marsilac: começou às 11:00 pelas imagens do CGE.
    borda.ampliada = ampliada
    assert borda.chegada_da_chuva(*MARSILAC, agora=AGORA).minutos == pytest.approx(32, abs=3)


def test_chuva_dentro_da_imagem_do_cge(borda: LeituraRadar, ampliada) -> None:
    """Na zona leste, a chuva que vem do oeste atravessa a cidade toda: está
    na imagem do CGE e a previsão é de confiança alta."""
    borda.ampliada = ampliada
    chegada = borda.chegada_da_chuva(*CIDADE_TIRADENTES, agora=AGORA)

    assert chegada.minutos == pytest.approx(2, abs=2)
    assert chegada.fonte == FONTE_CGE
    assert chegada.confianca == "alta"


def test_fim_da_chuva_na_borda(borda: LeituraRadar, ampliada) -> None:
    """Na borda oeste, a chuva que vem depois está fora da imagem do CGE.
    Com a ampliada, dá para ver onde ela acaba: parou entre 11:15 e 11:25."""
    sem = borda.fim_da_chuva(*EMBU_BORDA, agora=AGORA)
    assert sem.chuva_de_fora
    assert sem.minutos is None

    borda.ampliada = ampliada
    fim = borda.fim_da_chuva(*EMBU_BORDA, agora=AGORA)

    assert not fim.chuva_de_fora
    assert fim.minutos == pytest.approx(55, abs=6)
    assert fim.fonte == FONTE_RAINVIEWER
    assert fim.confianca == "media"


def test_ampliada_de_outra_hora_nao_vale(borda: LeituraRadar, ampliada) -> None:
    borda.ampliada = LeituraAmpliada(
        borda.horario - timedelta(minutes=40), ampliada.celulas, ampliada.colunas, ampliada.linhas
    )
    assert borda.chegada_da_chuva(*PARELHEIROS, agora=AGORA) is None
    assert borda.tem_chuva_na_regiao == borda.tem_chuva


# ------------------------------------------------------------------ previsão sintética

INICIO = datetime(2026, 11, 19, 17, 45, tzinfo=UTC)
PONTO = (-23.62, -46.80)  # 6 km dentro da borda oeste da imagem do CGE
# Movimento para leste, ~30 km/h (em células do CGE por minuto).
PARA_LESTE = Movimento(vx=1.43, vy=0, confianca=0.9, minutos=30, fonte=FONTE_RAINVIEWER)


def _ampliada_com_bloco(latitude: float, longitude: float, horario: datetime) -> LeituraAmpliada:
    """Imagem ampliada sem chuva, com um bloco moderado de ~6 km de lado."""
    vazia = ler_blocos([bloco_rainviewer_vazio()] * 2, horario)
    celulas = bytearray(vazia.celulas)
    x, y = _posicao(latitude, longitude)
    for linha in range(int(y) - 3, int(y) + 3):
        for coluna in range(int(x) - 3, int(x) + 3):
            celulas[linha * vazia.colunas + coluna] = MODERADA
    return LeituraAmpliada(horario, bytes(celulas), vazia.colunas, vazia.linhas)


def _cge_sem_chuva() -> LeituraRadar:
    leitura = ler_radar(SiteCge.fixture("radar_sem_chuva.jpg"), INICIO + timedelta(minutes=10))
    leitura.horario = INICIO
    leitura.movimento = PARA_LESTE
    return leitura


def test_chuva_sintetica_de_fora() -> None:
    """Bloco de chuva 20 km a oeste do ponto (fora da imagem do CGE), a
    ~30 km/h: chega em uns 40 minutos menos meio bloco."""
    leitura = _cge_sem_chuva()
    oeste = (PONTO[0], PONTO[1] - 20 / (111.32 * 0.916))
    assert leitura.chegada_da_chuva(*PONTO) is None

    leitura.ampliada = _ampliada_com_bloco(*oeste, INICIO)
    chegada = leitura.chegada_da_chuva(*PONTO)

    assert chegada.minutos == pytest.approx(34, abs=4)
    assert chegada.intensidade_maxima == "moderada"
    assert chegada.fonte == FONTE_RAINVIEWER


def test_ampliada_de_10_minutos_antes() -> None:
    """A imagem ampliada é 10 minutos mais velha que a do CGE: a chuva estava
    5 km mais a oeste (a 30 km/h) e chega na mesma hora."""
    leitura = _cge_sem_chuva()
    oeste = (PONTO[0], PONTO[1] - 20 / (111.32 * 0.916))
    leitura.ampliada = _ampliada_com_bloco(*oeste, INICIO)
    mesma_hora = leitura.chegada_da_chuva(*PONTO).minutos

    mais_a_oeste = (PONTO[0], PONTO[1] - 25 / (111.32 * 0.916))
    leitura.ampliada = _ampliada_com_bloco(*mais_a_oeste, INICIO - timedelta(minutes=10))

    assert leitura.chegada_da_chuva(*PONTO).minutos == pytest.approx(mesma_hora, abs=2)


def test_confianca() -> None:
    def mov(c: float) -> Movimento:
        return Movimento(1, 0, c, 10)

    assert confianca_da_previsao(FONTE_CGE, mov(0.9)) == "alta"
    assert confianca_da_previsao(FONTE_CGE, mov(0.65)) == "media"
    assert confianca_da_previsao(FONTE_RAINVIEWER, mov(0.9)) == "media"
    assert confianca_da_previsao(FONTE_CGE, mov(0.55)) == "baixa"


# ------------------------------------------------------------------ busca


@pytest.fixture
def site_rainviewer(site_cge) -> SiteCge:
    site_cge.rainviewer(
        [(QUADRO_0940, blocos_rainviewer("0940")), (QUADRO_1010, blocos_rainviewer("1010"))]
    )
    return site_cge


def test_busca_o_ultimo_quadro_e_o_de_30_minutos_antes(site_rainviewer) -> None:
    radar = RadarAmpliado()

    radar.atualizar(AGORA)

    assert radar.erro is None
    assert radar.leitura.horario == QUADRO_1010
    assert radar.leitura.movimento.vindo_de == "oeste"
    assert radar.blocos_baixados == 4
    assert radar.leitura_valida(AGORA) is radar.leitura
    # Velha demais para a previsão.
    assert radar.leitura_valida(QUADRO_1010 + timedelta(minutes=46)) is None


def test_nao_consulta_de_novo_tao_cedo(site_rainviewer) -> None:
    radar = RadarAmpliado()
    radar.atualizar(AGORA)
    consultas = len(site_rainviewer.consultas)

    radar.atualizar(AGORA + timedelta(minutes=2))
    assert len(site_rainviewer.consultas) == consultas

    # Depois de 4 minutos consulta a lista, mas não baixa de novo o que já leu.
    radar.atualizar(AGORA + timedelta(minutes=5))
    assert site_rainviewer.consultas[consultas:] == [URL_MAPAS]
    assert radar.blocos_baixados == 4


def test_falha_mantem_a_ultima_leitura(site_rainviewer) -> None:
    radar = RadarAmpliado()
    radar.atualizar(AGORA)
    leitura = radar.leitura

    site_rainviewer.paginas[URL_MAPAS] = 502
    radar.atualizar(AGORA + timedelta(minutes=5))
    assert "502" in radar.erro
    assert radar.leitura is leitura

    site_rainviewer.paginas[URL_MAPAS] = None  # fora do ar
    radar.atualizar(AGORA + timedelta(minutes=10))
    assert radar.erro


def test_bloco_quebrado(site_cge) -> None:
    site_cge.rainviewer([(QUADRO_1010, {72: b"lixo", 73: b"lixo"})])
    radar = RadarAmpliado()

    radar.atualizar(AGORA)

    assert "não formam uma imagem" in radar.erro
    assert radar.leitura is None
