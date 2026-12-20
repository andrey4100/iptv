#!/usr/bin/env python3
"""
Сборщик кастомного русского IPTV плейлиста.

Что делает:
  1. Скачивает каталоги iptv-org для поиска метаданных (логотипов и tvg-id).
  2. Берёт список категорий и каналов только из channels.py.
  3. Для пользовательских прямых ссылок сохраняет URL без автоматической
     замены и не удаляет канал из-за временной недоступности потока.
  4. При наличии совпадения дополняет запись логотипом и tvg-id из каталога.
  5. Прописывает источник EPG (программа передач) в шапку.
  6. Сохраняет основной плейлист и список хостов для обхода геоблокировок.
     USB-копию не изменяет.

Запуск:  python3 build.py
"""

from __future__ import annotations

import re
import sys
import difflib
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from channels import CATEGORIES, BLOCKLIST_PATTERNS

ROOT = Path(__file__).resolve().parent
SOURCE_URLS = [
    # Каталоги используются только как справочник метаданных (tvg-id и лого).
    # В итоговый плейлист попадают исключительно каналы из channels.py.
    "https://iptv-org.github.io/iptv/countries/ru.m3u",
    # Дополнительные каталоги расширяют поиск логотипов и EPG-идентификаторов.
    "https://iptv-org.github.io/iptv/categories/religious.m3u",
    "https://iptv-org.github.io/iptv/categories/movies.m3u",
    "https://iptv-org.github.io/iptv/categories/news.m3u",
    "https://iptv-org.github.io/iptv/categories/documentary.m3u",
    "https://iptv-org.github.io/iptv/categories/kids.m3u",
    "https://iptv-org.github.io/iptv/categories/music.m3u",
    "https://iptv-org.github.io/iptv/categories/sports.m3u",
    "https://iptv-org.github.io/iptv/categories/entertainment.m3u",
]
EPG_URL = "https://iptvx.one/EPG"
OUT_MAIN = ROOT / "playlist.m3u"
OUT_HOSTS = ROOT / "bypass-hosts.txt"

QUALITY_ORDER = ["1080", "720", "576", "540", "480", "450", "360", "240", ""]
EXTINF_RE = re.compile(r'#EXTINF:-?\d+\s*(.*),([^,]+)$')


@dataclass
class Channel:
    name: str          # отображаемое имя из исходника
    attrs: str         # сырые атрибуты EXTINF (tvg-id, tvg-logo, http-user-agent, ...)
    url: str           # URL потока


def fetch_source() -> str:
    """Скачать и склеить все источники в одну простыню."""
    parts: list[str] = []
    for url in SOURCE_URLS:
        print(f"→ скачиваю: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "iptv-builder/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read().decode("utf-8", errors="replace")
        print(f"  получено {len(data):,} байт")
        parts.append(data)
    return "\n".join(parts)


def parse(playlist: str) -> list[Channel]:
    channels: list[Channel] = []
    extinf: str | None = None
    for raw in playlist.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            extinf = line
        elif line.startswith("#"):
            # любые другие директивы пропускаем (EXTM3U, EXTVLCOPT и т.п.)
            continue
        else:
            if extinf is None:
                continue
            m = EXTINF_RE.match(extinf)
            if not m:
                extinf = None
                continue
            attrs, name = m.group(1).strip(), m.group(2).strip()
            channels.append(Channel(name=name, attrs=attrs, url=line))
            extinf = None
    print(f"  распарсено {len(channels)} каналов")
    return channels


def normalize_diag_text(value: str) -> str:
    """Нормализовать название для диагностического сравнения."""
    value = value.lower().replace("ё", "е")
    value = re.sub(r"\(\d{3,4}[ip]?\)", " ", value)
    value = re.sub(r"[^a-zа-я0-9]+", " ", value)
    return " ".join(value.split())


def print_missing_diagnostics(catalog: list[Channel], missing: list[tuple[str, str]]) -> None:
    """Для каждого ненайденного канала показать возможные совпадения в источниках.

    Функция только читает каталог и печатает подсказки. Она не меняет
    правила поиска, список каналов или итоговый плейлист.
    """
    specs = {
        (cat["title"], spec["name"]): spec
        for cat in CATEGORIES
        for spec in cat["channels"]
    }
    print("\n🔎 общая диагностика всех ненайденных каналов:")
    print(f"  проверяется целей: {len(missing)}")

    for category, target in missing:
        spec = specs.get((category, target), {})
        target_norm = normalize_diag_text(target)
        target_tokens = [t for t in target_norm.split() if len(t) >= 3]
        # Короткие аббревиатуры (РБК, TNT, FX) проверяем только как отдельные слова.
        short_tokens = [t for t in target_norm.split() if len(t) <= 3 and t.isalnum()]
        patterns = []
        for pattern in spec.get("patterns", []):
            try:
                patterns.append(re.compile(pattern, re.IGNORECASE))
            except re.error:
                pass

        ranked = []
        for channel in catalog:
            name_norm = normalize_diag_text(channel.name)
            searchable = normalize_diag_text(channel.name + " " + channel.attrs)
            tokens_hit = sum(1 for token in target_tokens if token in searchable)
            short_hit = sum(1 for token in short_tokens
                            if re.search(r"(?<![a-zа-я0-9])" + re.escape(token) + r"(?![a-zа-я0-9])", searchable))
            pattern_hit = any(rx.search(channel.name) or rx.search(channel.attrs) for rx in patterns)
            ratio = difflib.SequenceMatcher(None, target_norm, name_norm).ratio() if target_norm and name_norm else 0.0
            # Для коротких/общих названий не допускаем случайные совпадения по частям слов.
            if pattern_hit or tokens_hit or short_hit or ratio >= 0.48:
                score = (100 if pattern_hit else 0) + tokens_hit * 12 + short_hit * 15 + ratio * 20
                host = urllib.parse.urlparse(channel.url).hostname or ""
                tvg_id = re.search(r'tvg-id="([^"]+)"', channel.attrs, re.IGNORECASE)
                ranked.append((score, channel.name, tvg_id.group(1) if tvg_id else "", host))

        # Удаляем дубли по исходному имени, оставляя лучший результат.
        best = {}
        for item in ranked:
            key = item[1]
            if key not in best or item[0] > best[key][0]:
                best[key] = item
        candidates = sorted(best.values(), key=lambda x: (-x[0], x[1]))[:10]

        print(f"\n  {category} → {target}:")
        if not candidates:
            print("    — похожих записей в загруженных источниках не обнаружено")
            continue
        for score, name, tvg_id, host in candidates:
            details = []
            if tvg_id:
                details.append(f"tvg-id={tvg_id}")
            if host:
                details.append(f"host={host}")
            suffix = f" [{'; '.join(details)}]" if details else ""
            print(f"    • {name}{suffix}")


def quality_score(name: str, prefer: str) -> int:
    """Чем меньше — тем лучше. Прямое совпадение с prefer — 0."""
    m = re.search(r"\((\d{3,4})[ip]?\)", name)
    actual = m.group(1) if m else ""
    if prefer and actual == prefer:
        return 0
    try:
        return abs(QUALITY_ORDER.index(actual) - QUALITY_ORDER.index(prefer))
    except ValueError:
        return 99


def is_blocked(name: str) -> bool:
    return any(re.search(p, name) for p in BLOCKLIST_PATTERNS)


def find_channel(spec: dict, pool: list[Channel]) -> Channel | None:
    """Найти лучшее совпадение для одного канала по списку patterns."""
    for pattern in spec["patterns"]:
        rx = re.compile(pattern, re.IGNORECASE)
        candidates = [c for c in pool if rx.search(c.name) and not is_blocked(c.name)]
        if not candidates:
            continue
        candidates.sort(key=lambda c: quality_score(c.name, spec.get("prefer", "")))
        return candidates[0]
    return None


def patch_attrs(attrs: str, group: str, display: str) -> str:
    """Заменить/добавить group-title и tvg-name в атрибутах EXTINF."""
    # group-title
    if 'group-title="' in attrs:
        attrs = re.sub(r'group-title="[^"]*"', f'group-title="{group}"', attrs)
    else:
        attrs += f' group-title="{group}"'
    # tvg-name (для EPG-совмещения)
    if 'tvg-name="' in attrs:
        attrs = re.sub(r'tvg-name="[^"]*"', f'tvg-name="{display}"', attrs)
    else:
        attrs += f' tvg-name="{display}"'
    return attrs.strip()


def find_metadata_channel(spec: dict, pool: list[Channel]) -> Channel | None:
    """Найти запись источника только для метаданных прямого пользовательского потока.

    URL пользовательского канала не заменяется: из совпадения берём только
    tvg-id и tvg-logo, чтобы автоматически подтягивать EPG и обложку там,
    где соответствующий канал уже есть в открытом каталоге.
    """
    aliases = {
        "Первый канал": ["Channel One (Russia)", "Channel One"],
        "Россия 1": ["Russia-1", "Russia 1"],
        "НТВ": ["NTV"],
        "СТС": ["STS"],
        "ТНТ": ["TNT"],
        "Домашний": ["Domashniy"],
        "Пятый канал": ["Channel 5 (Russia)", "Channel 5"],
        "ТВ-3": ["TV-3"],
        "Пятница!": ["Pyatnitsa!"],
        "Россия К": ["Russia-K", "Russia K"],
        "Россия 24": ["Russia-24", "Russia 24"],
        "Звезда": ["Zvezda"],
        "Муз-ТВ": ["Muz-TV", "Muz TV"],
        "ОТР": ["OTR"],
        "ТВ ЦЕНТР - Москва": ["TV Centr", "TV Center"],
        "РБК": ["RBK"],
        "Мир 24": ["Mir 24"],
        "Суббота!": ["Subbota!"],
        "ТНТ4": ["TNT4"],
        "Авто Плюс": ["Auto Plus"],
        "Наука": ["Nauka"],
        "История": ["Istoriya"],
        "365 дней ТВ": ["365 Days TV"],
        "Доктор": ["Doctor"],
        "Т24": ["T24"],
        "Охотник и рыболов": ["Okhota i rybalka"],
        "Моя Планета": ["Moya Planeta"],
        "Поехали!": ["Poehali!"],
        "Мужское кино": ["Muzhskoe kino"],
        "TV1000": ["viju TV1000", "TV1000"],
        "viju TV1000 Action HD": ["TV1000 Action", "viju TV1000 Action"],
        "viju TV1000 Русское HD": ["viju TV1000 russkoe", "TV1000 Русское"],
        "Матч ТВ": ["Match TV", "Match! TV"],
        "Матч! Арена": ["Match! Arena", "Match Arena"],
        "Матч! Игра": ["Match! Igra", "Match Igra"],
        "Матч! Боец": ["Match! Boets", "Match Boets"],
        "Матч! Премьер": ["Match! Premier", "Match Premier"],
        "КХЛ": ["KHL"],
        "NHL": ["NHL"],
        "Eurosport 1": ["Eurosport 1"],
        "GB News": ["GB News"],
        "Sky News": ["Sky News"],
        "Sky News Australia": ["Sky News Australia"],
        "Bloomberg Television": ["Bloomberg Television", "Bloomberg"],
        "CBS News": ["CBS News 24/7", "CBS News"],
        "ABC News": ["ABC News", "ABC News Australia"],
        "BBC Earth": ["BBC Earth"],
        "History Hit": ["History Hit"],
        "History Asia": ["History Asia"],
        "Top Gear": ["Top Gear"],
        "Adventure Earth": ["Adventure Earth"],
        "Backstage": ["Backstage"],
        "Autentic History": ["Autentic History"],
        "Bloomberg Originals": ["Bloomberg Originals"],
        "BritBox Mysteries": ["BritBox Mysteries"],
        "CGTN Documentary": ["CGTN Documentary"],
    }
    wanted = {normalize_diag_text(spec.get("name", ""))}
    wanted.update(normalize_diag_text(x) for x in aliases.get(spec.get("name", ""), []))
    for channel in pool:
        if normalize_diag_text(channel.name) in wanted:
            return channel
    return None


def build_playlist(catalog: list[Channel]) -> tuple[str, list[tuple[str, str]]]:
    lines = [f'#EXTM3U url-tvg="{EPG_URL}" x-tvg-url="{EPG_URL}"']
    missing: list[tuple[str, str]] = []  # (категория, имя)
    matched = 0

    for cat in CATEGORIES:
        for spec in cat["channels"]:
            # URL-override: если в spec прописан url — берём его, не ищем
            # в iptv-org. Используется для каналов, найденных в smolnp
            # или других сторонних источниках. Логотип можно задать через
            # spec["logo"], user-agent — через spec["ua"].
            if spec.get("url"):
                metadata = find_metadata_channel(spec, catalog)
                metadata_logo = re.search(r'tvg-logo="([^"]+)"', metadata.attrs, re.IGNORECASE) if metadata else None
                metadata_id = re.search(r'tvg-id="([^"]+)"', metadata.attrs, re.IGNORECASE) if metadata else None
                logo = spec.get("logo", "") or (metadata_logo.group(1) if metadata_logo else "")
                ua = spec.get("ua", "")
                attrs = f'tvg-name="{spec["name"]}"'
                tvg_id = spec.get("tvg_id", "") or (metadata_id.group(1) if metadata_id else "")
                if tvg_id:
                    attrs += f' tvg-id="{tvg_id}"'
                if logo:
                    attrs += f' tvg-logo="{logo}"'
                if ua:
                    attrs += f' http-user-agent="{ua}"'
                extra_attrs = spec.get("extra_attrs", "")
                if extra_attrs:
                    attrs += f' {extra_attrs}'
                attrs += f' group-title="{cat["title"]}"'
                lines.append(f"#EXTINF:-1 {attrs},{spec['name']}")
                lines.append(spec["url"])
                matched += 1
                continue

            ch = find_channel(spec, catalog)
            if ch is None:
                missing.append((cat["title"], spec["name"]))
                continue
            attrs = patch_attrs(ch.attrs, cat["title"], spec["name"])
            lines.append(f"#EXTINF:-1 {attrs},{spec['name']}")
            lines.append(ch.url)
            matched += 1

    print(f"  собрано: {matched}, не найдено: {len(missing)}")
    return "\n".join(lines) + "\n", missing


def extract_hosts(content: str) -> list[str]:
    """Вытащить уникальные хосты потоков для router-side PBR-bypass.

    Парсим все строки, которые выглядят как URL (http/https/rtmp), достаём
    netloc, отбрасываем порт и приводим к lower-case. Список используется
    роутером, чтобы развернуть его в IP-set и заворачивать IPTV-трафик
    мимо AWG-туннеля (см. README раздел про gео-блокировку).
    """
    hosts: set[str] = set()
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = urllib.parse.urlparse(line)
        if parsed.scheme not in {"http", "https", "rtmp", "rtmps"}:
            continue
        host = parsed.hostname
        if host:
            hosts.add(host.lower())
    return sorted(hosts)


def write_outputs(content: str) -> None:
    OUT_MAIN.write_text(content, encoding="utf-8")
    print(f"✓ записано: {OUT_MAIN.relative_to(ROOT)}")

    hosts = extract_hosts(content)
    OUT_HOSTS.write_text("\n".join(hosts) + "\n", encoding="utf-8")
    print(f"✓ записано: {OUT_HOSTS.relative_to(ROOT)} ({len(hosts)} хостов)")


def main() -> int:
    try:
        source = fetch_source()
    except Exception as exc:
        print(f"✗ ошибка скачивания: {exc}", file=sys.stderr)
        return 1

    catalog = parse(source)
    if not catalog:
        print("✗ источник пустой", file=sys.stderr)
        return 1

    content, missing = build_playlist(catalog)
    print_missing_diagnostics(catalog, missing)
    write_outputs(content)

    if missing:
        print("\n⚠ не нашлись в источнике (значит исключены из плейлиста):")
        for cat, name in missing:
            print(f"   {cat} → {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
