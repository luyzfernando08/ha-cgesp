"""Radar ampliado (RainViewer), sem dependência do Home Assistant.

A imagem do radar do CGE cobre só a capital (~54 x 78 km). Quem mora perto
de uma borda, com a chuva vindo justamente desse lado, recebe o aviso tarde
ou nem recebe: a chuva que vai chegar ainda está do lado de fora. O
RainViewer junta os radares do Brasil num mapa só; daqui sai uma imagem de
~280 x 500 km em volta da capital, que serve para:

- continuar o "olhar para trás" da previsão quando ele sai da imagem do CGE
  (`LeituraRadar.ampliada`);
- medir o movimento da chuva numa área grande e em 30 minutos, mais estável
  do que em 10 minutos só na capital.

A intensidade no local e a chuva mais próxima continuam vindo do CGE, que tem
mais detalhe (~350 m contra ~1,1 km) e é o radar de referência da cidade.

API pública e gratuita, sem chave: https://www.rainviewer.com/api.html. No
plano gratuito, o zoom máximo é 7 e o esquema de cores é sempre o "Universal
Blue", não importa o pedido. Os termos pedem o crédito "Weather data by
RainViewer" e permitem uso pessoal.
"""
from __future__ import annotations

import io
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property

import requests
from PIL import Image

from .cge_radar import (
    CONFIANCA_MINIMA,
    FONTE_RAINVIEWER,
    FORTE,
    FRACA,
    KM_CELULA_X,
    KM_CELULA_Y,
    MODERADA,
    MUITO_FORTE,
    SEM_CHUVA,
    Movimento,
    deslocamento_por_correlacao,
    grade_para_correlacao,
)

URL_MAPAS = "https://api.rainviewer.com/public/weather-maps.json"
CREDITO = "Weather data by RainViewer"
TEMPO_LIMITE = 20  # segundos por consulta

# Blocos (tiles) no zoom 7, de 512 px: a coluna 47 vai de 47,8° a 45,0° de
# longitude oeste; as linhas 72 e 73, de 21,9° a 27,1° de latitude sul. A
# capital fica a mais de 100 km de todas as bordas (o litoral entra para as
# frentes frias, que chegam pelo sul).
ZOOM = 7
TAMANHO_BLOCO = 512
COLUNA_BLOCO = 47
LINHAS_BLOCO = (72, 73)
# O bloco de 512 px é o de 256 ampliado: cada 2 x 2 pixels são uma célula.
REDUCAO = 2
_ESCALA = TAMANHO_BLOCO * 2**ZOOM  # pixels do mundo inteiro, no zoom 7
_X0 = COLUNA_BLOCO * TAMANHO_BLOCO
_Y0 = LINHAS_BLOCO[0] * TAMANHO_BLOCO
_LATITUDE_REFERENCIA = -23.6
# Tamanho de uma célula em km (Mercator: igual nos dois eixos numa latitude).
KM_CELULA = 40075.016686 * math.cos(math.radians(_LATITUDE_REFERENCIA)) / _ESCALA * REDUCAO

# dBZ a partir dos quais conta cada nível. Comparado com o CGE no mesmo
# horário (2/12/2026), a partir de 20 dBZ concorda em ~87% das células sobre
# chover ou não; os níveis acima batem só aproximadamente (outro radar).
LIMIARES_DBZ = ((50, MUITO_FORTE), (40, FORTE), (30, MODERADA), (20, FRACA))

# Esquema "Universal Blue" (RGBA), de -10 a 65 dBZ, da tabela oficial:
# https://www.rainviewer.com/files/rainviewer_api_colors_table.csv
_DBZ_INICIAL = -10
_UNIVERSAL_BLUE = (
    0x63615914, 0x66635A19, 0x69665C1E, 0x6C685D24, 0x6F6B5F29, 0x726E612E,
    0x75706234, 0x78736439, 0x7C75653E, 0x7F786744, 0x827B6949, 0x857D6A4E,
    0x88806C54, 0x8B826D59, 0x8E856F5E, 0x92887164, 0x9E93756E, 0xAA9E7978,
    0xB6A97E82, 0xC2B4828C, 0xCEC08796, 0xD2C48BA0, 0xD6C88FAA, 0xDACC93B4,
    0xDED097BE, 0x88DDEEFF, 0x6CD1EBFF, 0x51C5E8FF, 0x36BAE5FF, 0x1BAEE2FF,
    0x00A3E0FF, 0x009AD5FF, 0x0091CAFF, 0x0088BFFF, 0x007FB4FF, 0x0077AAFF,
    0x0070A3FF, 0x00699CFF, 0x006295FF, 0x005B8EFF, 0x005588FF, 0x005180FF,
    0x004E78FF, 0x004A70FF, 0x004768FF, 0xFFEE00FF, 0xFFE000FF, 0xFFD200FF,
    0xFFC500FF, 0xFFB700FF, 0xFFAA00FF, 0xFF9F00FF, 0xFF9500FF, 0xFF8B00FF,
    0xFF8100FF, 0xFF4400FF, 0xF23600FF, 0xE62800FF, 0xD91B00FF, 0xCD0D00FF,
    0xC10000FF, 0xA80000FF, 0x8F0000FF, 0x760000FF, 0x5D0000FF, 0xFFAAFFFF,
    0xFF9FFFFF, 0xFF95FFFF, 0xFF8BFFFF, 0xFF81FFFF, 0xFF77FFFF, 0xFF6CFFFF,
    0xFF62FFFF, 0xFF58FFFF, 0xFF4EFFFF, 0xFFFFFFFF,
)


def _rgba(valor: int) -> tuple[int, int, int, int]:
    return (valor >> 24, (valor >> 16) & 0xFF, (valor >> 8) & 0xFF, valor & 0xFF)


_PALETA: dict[tuple[int, int, int, int], int] = {}
for _indice, _valor in enumerate(_UNIVERSAL_BLUE):
    _PALETA.setdefault(_rgba(_valor), _DBZ_INICIAL + _indice)


def dbz_da_cor(rgba: tuple[int, int, int, int]) -> int | None:
    """dBZ de um pixel; None se transparente (sem eco). Uma cor fora da
    tabela (não deveria acontecer: o PNG não perde cor) fica com a mais
    parecida."""
    if rgba[3] == 0:
        return None
    dbz = _PALETA.get(rgba)
    if dbz is None:
        dbz = min(
            _PALETA.items(), key=lambda item: sum((a - b) ** 2 for a, b in zip(item[0], rgba))
        )[1]
    return dbz


def nivel_do_dbz(dbz: int | None) -> int:
    if dbz is None:
        return SEM_CHUVA
    for limiar, nivel in LIMIARES_DBZ:
        if dbz >= limiar:
            return nivel
    return SEM_CHUVA


# Movimento: imagens com ~30 minutos de diferença (de 20 a 40).
INTERVALO_MOVIMENTO = (timedelta(minutes=20), timedelta(minutes=40))
INTERVALO_MOVIMENTO_IDEAL = timedelta(minutes=30)
_VELOCIDADE_MAXIMA_KMH = 100
# A lista de quadros muda a cada 10 minutos: não consulta mais que isso.
INTERVALO_CONSULTA = timedelta(minutes=4)
# Uma leitura mais velha que isso não serve para a previsão.
VALIDADE = timedelta(minutes=45)


class RainViewerErro(Exception):
    """Resposta do RainViewer que não deu para ler."""


@dataclass(frozen=True)
class Quadro:
    horario: datetime
    caminho: str  # ex.: /v2/radar/45752eb2f08b


def ler_quadros(conteudo: bytes) -> tuple[str, list[Quadro]]:
    """(host, quadros do radar em ordem de horário) da lista weather-maps.json."""
    try:
        dados = json.loads(conteudo)
        host = dados["host"]
        quadros = [
            Quadro(datetime.fromtimestamp(int(q["time"]), timezone.utc), str(q["path"]))
            for q in dados["radar"]["past"]
        ]
    except (ValueError, KeyError, TypeError) as err:
        raise RainViewerErro(f"lista de quadros inválida ({type(err).__name__})") from err
    if not isinstance(host, str) or not quadros:
        raise RainViewerErro("lista de quadros vazia")
    return host, sorted(quadros, key=lambda q: q.horario)


def url_bloco(host: str, quadro: Quadro, linha: int) -> str:
    # Esquema de cores 2 (o gratuito usa sempre o Universal Blue), sem
    # suavização e sem neve: 0_0.
    return f"{host}{quadro.caminho}/{TAMANHO_BLOCO}/{ZOOM}/{COLUNA_BLOCO}/{linha}/2/0_0.png"


def _posicao(latitude: float, longitude: float) -> tuple[float, float]:
    """Coluna e linha (fracionárias) da célula na imagem ampliada."""
    x = (longitude + 180) / 360 * _ESCALA
    seno = math.sin(math.radians(latitude))
    y = (0.5 - math.log((1 + seno) / (1 - seno)) / (4 * math.pi)) * _ESCALA
    return (x - _X0) / REDUCAO, (y - _Y0) / REDUCAO


@dataclass
class LeituraAmpliada:
    horario: datetime  # hora do quadro do RainViewer
    celulas: bytes  # nível de cada célula (linha a linha)
    colunas: int
    linhas: int
    movimento: Movimento | None = field(default=None, compare=False)

    def nivel_em(self, latitude: float, longitude: float) -> int | None:
        """Intensidade no ponto; None fora da imagem."""
        x, y = _posicao(latitude, longitude)
        coluna, linha = math.floor(x), math.floor(y)
        if not (0 <= coluna < self.colunas and 0 <= linha < self.linhas):
            return None
        return self.celulas[linha * self.colunas + coluna]

    @cached_property
    def _quantas_com_chuva(self) -> int:
        return sum(1 for nivel in self.celulas if nivel)

    @property
    def tem_chuva(self) -> bool:
        return self._quantas_com_chuva > 0

    def area_com_chuva(self) -> float:
        return self._quantas_com_chuva / len(self.celulas) if self.celulas else 0.0

    def tem_chuva_perto(self, latitude: float, longitude: float, km: float) -> bool:
        """Alguma célula com chuva a menos de `km` do ponto."""
        cx, cy = _posicao(latitude, longitude)
        raio = km / KM_CELULA
        for linha in range(max(0, int(cy - raio)), min(self.linhas, int(cy + raio) + 1)):
            inicio = linha * self.colunas
            for coluna in range(max(0, int(cx - raio)), min(self.colunas, int(cx + raio) + 1)):
                if self.celulas[inicio + coluna] and math.hypot(coluna - cx, linha - cy) <= raio:
                    return True
        return False


def ler_blocos(blocos: list[bytes], horario: datetime) -> LeituraAmpliada:
    """Lê os blocos PNG (um por linha de LINHAS_BLOCO, de cima para baixo)."""
    if len(blocos) != len(LINHAS_BLOCO):
        raise RainViewerErro(f"{len(blocos)} blocos, esperado {len(LINHAS_BLOCO)}")
    imagens = []
    for conteudo in blocos:
        try:
            imagem = Image.open(io.BytesIO(conteudo))
            imagem.load()
        except (OSError, ValueError) as err:
            raise RainViewerErro(
                f"{len(conteudo)} bytes que não formam uma imagem ({type(err).__name__})"
            ) from err
        if imagem.size != (TAMANHO_BLOCO, TAMANHO_BLOCO):
            # Ex.: o aviso "Zoom Level Not Supported", de 256 px.
            raise RainViewerErro(f"bloco de {imagem.size}, esperado {TAMANHO_BLOCO} px")
        imagens.append(imagem.convert("RGBA"))
    lado = TAMANHO_BLOCO // REDUCAO
    colunas, linhas = lado, lado * len(imagens)
    celulas = bytearray(colunas * linhas)
    niveis: dict[tuple[int, int, int, int], int] = {}
    for indice, imagem in enumerate(imagens):
        reduzida = imagem.resize((lado, lado), Image.Resampling.NEAREST)
        dados = (
            reduzida.get_flattened_data()
            if hasattr(reduzida, "get_flattened_data")
            else reduzida.getdata()
        )
        inicio = indice * lado * colunas
        for posicao, rgba in enumerate(dados):
            if rgba[3] == 0:
                continue
            nivel = niveis.get(rgba)
            if nivel is None:
                nivel = niveis[rgba] = nivel_do_dbz(dbz_da_cor(rgba))
            celulas[inicio + posicao] = nivel
    return LeituraAmpliada(horario, bytes(celulas), colunas, linhas)


def medir_movimento_ampliado(
    anterior: LeituraAmpliada, atual: LeituraAmpliada
) -> Movimento | None:
    """Velocidade da chuva entre dois quadros, já nas células da imagem do
    CGE (para a previsão usar direto). None sem chuva, com intervalo fora de
    INTERVALO_MOVIMENTO ou correlação fraca."""
    intervalo = atual.horario - anterior.horario
    if not INTERVALO_MOVIMENTO[0] <= intervalo <= INTERVALO_MOVIMENTO[1]:
        return None
    if not (anterior.tem_chuva and atual.tem_chuva):
        return None
    minutos = intervalo.total_seconds() / 60
    alcance = math.ceil(_VELOCIDADE_MAXIMA_KMH / 60 * minutos / KM_CELULA)
    resultado = deslocamento_por_correlacao(
        grade_para_correlacao(anterior.celulas, anterior.colunas, anterior.linhas),
        grade_para_correlacao(atual.celulas, atual.colunas, atual.linhas),
        alcance,
        margem=alcance + 2,
    )
    if resultado is None or resultado[0] < CONFIANCA_MINIMA:
        return None
    correlacao, dx, dy = resultado
    km_x, km_y = dx * KM_CELULA / minutos, dy * KM_CELULA / minutos
    return Movimento(
        km_x / KM_CELULA_X, km_y / KM_CELULA_Y, round(correlacao, 3), minutos, FONTE_RAINVIEWER
    )


class RadarAmpliado:
    """Busca os quadros do RainViewer (o último e o de ~30 minutos antes,
    para o movimento) e guarda a leitura. Os blocos já lidos não são baixados
    de novo. Uma falha não é grave: a previsão volta a usar só o CGE.

    Bloqueante (requests): chamar fora do loop de eventos."""

    def __init__(self) -> None:
        self.leitura: LeituraAmpliada | None = None
        self.erro: str | None = None
        self.consultado_em: datetime | None = None
        self.blocos_baixados = 0
        self._lidas: dict[str, LeituraAmpliada] = {}

    def atualizar(self, agora: datetime) -> None:
        if self.consultado_em is not None and agora - self.consultado_em < INTERVALO_CONSULTA:
            return
        self.consultado_em = agora
        try:
            self._atualizar()
        except (requests.exceptions.RequestException, RainViewerErro, OSError, ValueError) as err:
            # OSError/ValueError: imagem que o Pillow não consegue abrir.
            self.erro = str(err) or type(err).__name__
        else:
            self.erro = None

    def _atualizar(self) -> None:
        resposta = requests.get(URL_MAPAS, timeout=TEMPO_LIMITE)
        resposta.raise_for_status()
        host, quadros = ler_quadros(resposta.content)
        ultimo = quadros[-1]
        candidatos = [
            q
            for q in quadros
            if INTERVALO_MOVIMENTO[0] <= ultimo.horario - q.horario <= INTERVALO_MOVIMENTO[1]
        ]
        anterior = min(
            candidatos,
            key=lambda q: abs(ultimo.horario - q.horario - INTERVALO_MOVIMENTO_IDEAL),
            default=None,
        )
        lidas = {}
        for quadro in (anterior, ultimo):
            if quadro is not None:
                lidas[quadro.caminho] = self._lidas.get(quadro.caminho) or self._baixar(
                    host, quadro
                )
        self._lidas = lidas
        atual = lidas[ultimo.caminho]
        if anterior is not None and atual.movimento is None:
            atual.movimento = medir_movimento_ampliado(lidas[anterior.caminho], atual)
        self.leitura = atual

    def _baixar(self, host: str, quadro: Quadro) -> LeituraAmpliada:
        blocos = []
        for linha in LINHAS_BLOCO:
            resposta = requests.get(url_bloco(host, quadro, linha), timeout=TEMPO_LIMITE)
            resposta.raise_for_status()
            blocos.append(resposta.content)
            self.blocos_baixados += 1
        return ler_blocos(blocos, quadro.horario)

    def leitura_valida(self, agora: datetime) -> LeituraAmpliada | None:
        """A última leitura, se não for velha demais."""
        if self.leitura is None or agora - self.leitura.horario > VALIDADE:
            return None
        return self.leitura
