"""
媒体库修复:检测"按当前改名规则重算的结果"与磁盘实际文件之间的落差,以及数据库里
指向已不存在文件/目录的孤儿记录,供设置页"修复媒体库"功能调用。

设计前提(详见server端调研结论,不要在这里再引入"迁移library_root/download_root"
之类的逻辑):
- RenamedFile.target_relative_path / LocalMedia.folder_name 本身就是相对library_root
  存储的,library_root换目录后不需要迁移这两张表,只需要用当前的library_root重新
  跑一遍下面的检查即可自然覆盖。
- 已整理完的文件,重算时优先用RenamedFile.original_path(种子内部的原始文件名,
  下载时首次改名就是拿它算出当前结果的)当输入,不信任"重新解析磁盘上已经是
  本程序自己产出的文件名"——后者对番名本身带书名号/方括号一类标点的番剧不安全,
  重新解析可能把标题自己的一截文字误判成字幕组,形成"结果反过来喂给自己"的
  有损自循环(实测案例:『你们先走我断后』这部番)。没有RenamedFile记录的文件
  (用户手动拖进库、从未走过整理流程)不在本程序的管理范围内,直接跳过、不参与
  重算,不去猜它该叫什么名字。
"""
import asyncio
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import or_
from sqlalchemy.orm import Session

import config_store
import models
import rename_engine
from routers.library import (
    VIDEO_EXTENSIONS,
    _bucket_name_for_subdir,
    get_library_root,
    scan_local_folder_structure,
)
from services import bgm_series_cache
from services.common import get_setting

# scan_local_folder_structure对没识别出结构的目录统一归进这个兜底桶——不确定这类
# 目录是不是番剧目录本来的组织方式,不参与重算,避免误判乱改。
_SKIPPED_BUCKETS = {"Specials/Others"}


def _normcase(path: Path) -> str:
    """跨平台安全的路径比较key:Windows下大小写不敏感、统一分隔符,POSIX下原样保留
    (docker/linux部署时library_root就在POSIX路径下,大小写本来就敏感)。"""
    return os.path.normcase(str(path))


def _same_relpath(relative_path: str) -> str:
    """只统一分隔符的相对路径比较key(不动大小写,POSIX下大小写是有意义的)。

    本模块对外产出的相对路径统一用正斜杠,但RenamedFile.target_relative_path
    历史数据存的是反斜杠(见services/staging.py::upsert_renamed_file),直接用
    ==比裸字符串永远匹配不上——那正是"物理文件改完名,数据库里的路径却从来
    没跟着更新"的根因。
    """
    return relative_path.replace("\\", "/")


def _to_db_relpath(relative_path: str) -> str:
    """写回RenamedFile.target_relative_path时用的形态:沿用库里既有的反斜杠风格,
    保证这一列不会同时出现两种分隔符(get_current_version_at_target是按精确
    字符串查这一列的,风格混了会查不到、导致版本冲突判断失效)。"""
    return relative_path.replace("/", "\\")


def _list_all_relpaths(anime_path: Path, library_root: Path) -> list[str]:
    """anime_path目录树下全部文件(不限扩展名)的相对路径,专门给find_sibling_subtitles
    当候选集用——scan_local_folder_structure为了给改名建议分季度桶,只收集视频文件,
    字幕/其他伴随文件根本不会出现在它的返回结果里;如果直接拿那份结果喂给
    find_sibling_subtitles,永远匹配不到任何字幕(实测发现的bug:sibling_subtitles
    在scan_rename_mismatches/scan_family_folder_merges两处一直是空列表)。
    """
    paths: list[str] = []
    if not anime_path.exists():
        return paths
    for dirpath, _dirnames, filenames in os.walk(anime_path):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            paths.append(os.path.relpath(full, str(library_root)).replace("\\", "/"))
    return paths


def _source_file_name_lookup(db: Session) -> dict[str, tuple[str, str]]:
    """target_relative_path(归一化)-> (原始种子内文件名basename, 当初的种子标题)。

    整理成功(status="done")的文件都有RenamedFile记录,original_path就是当初
    下载完成时真正用来算出改名结果的原始输入——重算时应该用它,不要重新解析
    磁盘上已经是本程序自己产出的文件名(见模块顶部说明,那样对番名本身带书名号/
    方括号一类标点的番剧不安全)。没有RenamedFile记录的文件不会出现在这份表里,
    调用方应该直接跳过,不去猜它该叫什么名字。

    种子标题一并带回来:改名结果里的"[字幕组][分辨率]"是从种子标题解析的,合集包
    里的文件名常常很裸("01.mkv"),这些元数据只在种子标题里。重算时不喂回同一个
    标题,算出来的名字就会比当初落地的少一截后缀、被判成mismatch,于是"修复媒体库"
    对这些文件永远提议改名、永不收敛。升级前落地的老行这一列为空,退回用原始文件名
    当种子标题(即本次修复之前的行为)。
    """
    lookup: dict[str, tuple[str, str]] = {}
    for row in (
        db.query(models.RenamedFile)
        .filter(models.RenamedFile.target_relative_path.isnot(None), models.RenamedFile.status == "done")
        .all()
    ):
        basename = row.original_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        lookup[_same_relpath(row.target_relative_path)] = (basename, row.torrent_title or basename)
    return lookup


def reset_season_cache(db: Session) -> int:
    """清空AnimeFamilyCache,让接下来的扫描按当前算法重新解析季度关系。返回清掉的行数。

    修复流程不能信任这张表的历史内容:季度归并算法演进过——早期版本给同一季拆播的
    每个cour各分配一个独立的season_ordinal(01/02/03/04/05),现在会把它们合并成
    同一季(01/01/02/02/03)。旧行留着会造成两种后果,而且都会动到用户的文件:
    1) 真正过时的目录(比如实际只有3季却存在Season 05)在旧表里反而是"合法编号",
       检查不出来、修不到;
    2) 每季的集数/前序累计集数全是按cour切的,拿它算跨季绝对编号换算会减错偏移量,
       把本来正确的文件改成错误集数(实测把S02E20改成了S02E09)。

    放在"扫描"入口而不是"应用修复"入口:apply_rename_fixes内部会重跑一次扫描做
    TOCTOU防护,如果等到apply才清缓存,界面上让用户确认的是旧缓存算出的建议、实际
    执行的却是重算后的新结果,等于"确认了A、改成了B",破坏这个功能"逐条人工确认后
    才动文件"的核心保证。
    """
    removed = db.query(models.AnimeFamilyCache).delete(synchronize_session=False)
    # 补番一览缓存(related_anime_cache)也建立在家族结构上,一并清掉。
    db.query(models.RelatedAnimeCache).delete(synchronize_session=False)
    db.commit()
    return removed


async def _resolve_season_table(db: Session, bgm_id: int) -> dict[str, dict]:
    """拿这部番的"每季集数/偏移量/季度本名"表(见bgm_series_cache.build_season_episode_table),
    它同时也是"当前算法下合法的季度编号集合"的权威来源。缓存未命中(这个bgm_id从没被
    下载/整理流程算过)时现查一次resolve_family_season_map补上。

    传进来的是**顶层文件夹自己的bgm_id**,必须先换算成Bangumi客观家族根再用:
    被用户"拆成单独一部"的条目自己就是一个顶层文件夹,但它在Bangumi结构里仍然是
    别人家族的成员。直接拿它当根去解析,_persist_family_map会把整个家族的
    source_bgm_id改写成它——实测无职转生第三季拆出去之后跑一次修复媒体库,
    整个无职转生家族的根就变成了第三季,此后新下载的无职转生会全落进第三季文件夹。
    而且settings.py每次扫描前都会reset_season_cache整表清空,每个文件夹都会命中
    这条路径,谁最后被处理谁当根,结果还是非确定的。
    """
    import bangumi_family  # 延迟导入,避免循环import

    from services.bgm_series_cache import (
        _persist_family_map, build_season_episode_table, resolve_auto_root,
    )

    main_bgm_id = await resolve_auto_root(db, bgm_id)

    has_cache = (
        db.query(models.AnimeFamilyCache)
        .filter(models.AnimeFamilyCache.source_bgm_id == main_bgm_id)
        .first()
        is not None
    )
    if not has_cache:
        try:
            family_map = await bangumi_family.resolve_family_season_map(main_bgm_id)
        except Exception:
            family_map = {}
        if family_map:
            _persist_family_map(db, main_bgm_id, family_map)

    return build_season_episode_table(db, main_bgm_id)


def _resolve_effective_season(season_num: str, season_table: dict[str, dict]) -> str | None:
    """把文件夹名上的季度编号,映射成当前算法下真实有效的season_ordinal。

    编号本身合法(在season_table里)就直接采用——比如无职转生磁盘上的Season 02/03、
    咒术回战的Season 02,这些内容本身是对的,不能因为别的原因去动它们。

    编号不合法(比如无职转生磁盘上残留的Season 05,而这个系列现在只有01/02/03)说明
    它来自更早期"按第几个cour顺序编号"的方案(1期→S01, 1期2クール→S02, 2期→S03,
    2期2クール→S04, 3期→S05)。按这个前提反推:取按首播日期排第NN个的那一季,
    用它真实的season_ordinal——无职转生的第5个cour属于第三期,正好得到"03"。
    NN超出总cour数时退回"最新的那一季"兜底。

    这是启发式,但扫描结果要用户逐条勾选确认后才会真正改文件,判错了用户不勾即可。
    """
    if not season_table:
        return None
    if season_num in season_table:
        return season_num

    # 按季度顺序把每一季的cour数展开成一个"第几个cour -> season_ordinal"的序列
    cour_sequence: list[str] = []
    for ordinal in sorted(season_table):
        cour_sequence.extend([ordinal] * max(season_table[ordinal]["cour_count"], 1))

    index = int(season_num) - 1
    if 0 <= index < len(cour_sequence):
        return cour_sequence[index]
    return sorted(season_table)[-1]


def _parse_season_bucket(bucket_name: str) -> str | None:
    """把"Season 05"这类桶名解析成两位数季度序号字符串"05";不是Season NN格式的
    桶名(剧场版/OVA/Other/未识别桶)返回None。"""
    m = re.match(r"^Season\s*0*(\d+)$", bucket_name)
    return f"{int(m.group(1)):02d}" if m else None


def _non_season_args(platform: str | None = None) -> dict:
    """非"Season NN"桶的重算参数:这些桶装的都是剧场版/OVA/花絮/够不上真季的旁支,
    本来就不套SxxExx编号,所以没有季度序号、也不需要集数偏移换算。

    注意这里不含season_hint——剧场版/OVA/Season 00桶的文件名是拿"这一部作品自己的
    标题"拼的(见rename_engine.preview_rename_file),那是按文件解析的,不是按桶
    一次算完的,调用方要对每个文件单独调_resolve_work_title()求值。
    """
    return {
        "season_ordinal": None,
        "platform": platform,
        "episode_offset": 0,
        "season_total_eps": None,
    }


# 文件名要靠"这一部作品自己的标题"来拼的桶(见rename_engine.preview_rename_file
# 的movie/ova/"有bgm_id但没季号"三个分支)。这些桶少了season_hint就会塌缩成家族
# 标题,必须逐文件解析出真实作品名,解析不出来就不该提改名建议。
# "Season 00"留在这里是为了老库:算不出季号的内容过去都堆在这个桶里,现在改成
# 按作品名建目录(extra_buckets),两种都要认。
_STATIC_WORK_TITLE_BUCKETS = {"剧场版", "劇場版", "OVA", "Season 00"}


def _is_work_title_bucket(bucket_name: str, extra_buckets: set[str] | None) -> bool:
    """这个桶里的文件名是不是靠"作品自己的标题"拼的。scan_rename_mismatches 和
    scan_family_folder_merges 共用这一个判定,两边不会漂移。"""
    return bucket_name in _STATIC_WORK_TITLE_BUCKETS or bucket_name in (extra_buckets or ())


def _family_members(db: Session, family_root: int | None) -> list:
    if not family_root:
        return []
    return (
        db.query(models.AnimeFamilyCache)
        .filter(models.AnimeFamilyCache.source_bgm_id == family_root)
        .all()
    )


def _resolve_work_title(
    db: Session, current_relative_path: str,
    family_root: int | None = None, bucket_name: str | None = None,
) -> str | None:
    """反查某个已落地文件"这一部作品自己的标题",拿不到返回None。

    剧场版/OVA的文件名是`{作品自己的标题}{字幕组分辨率后缀}`,不含集数也不含
    家族标题——重算时如果不把这个标题喂回去,preview_rename_file会回退成家族
    共用的anime_title,把副标题抹掉(实测:『机动战士高达 闪光的哈萨维』被提议
    改成『机动战士高达』,而原始种子名里只有罗马音Mobile_Suit_Gundam_Hathaway,
    改完再也还原不回来)。

    按可靠性从高到低试三条路,全程只查本地表、不发网络请求:

    1. StandaloneMedia.rel_path —— 剧场版/OVA 走这条。这张表是整理时按文件登记的,
       apply_rename_fixes/apply_family_merge 改完名都会同步 rel_path,长期可靠。
       但它**只在 media_type 是 movie/ova 时才登记**(见 organize.py 的
       upsert_standalone_media 调用点),TV 旁支从来没有行,所以还需要下面两条。
    2. 文件已经在作品名目录里 —— 直接拿桶名反查家族成员的 folder_bucket。
       目录名本来就是按那一部的作品名生成的,这是最直接的锚点。
    3. 文件还在老的 "Season 00" 桶里(**迁移路径**)—— 取文件名里 " - E"/" - S" 之前的
       主干,跟家族成员名做不区分大小写的匹配,最长匹配优先。这个桶的文件名主干
       本来就是本程序自己按作品全名写的,所以匹配得上;跟 organize.py 的
       _resolve_standalone_bgm_id 是同一个思路。

    三条都落空返回None,调用方跳过这个文件——宁可少提一条建议,也不拿家族标题硬拼。
    """
    row = (
        db.query(models.StandaloneMedia)
        .filter(models.StandaloneMedia.rel_path == _same_relpath(current_relative_path))
        .first()
    )
    if row and row.bgm_id:
        cached = (
            db.query(models.AnimeFamilyCache)
            .filter(models.AnimeFamilyCache.bgm_id == row.bgm_id)
            .first()
        )
        name = (cached.name or "").strip() if cached else ""
        if name:
            return name

    members = _family_members(db, family_root)
    if not members:
        return None

    if bucket_name and bucket_name not in _STATIC_WORK_TITLE_BUCKETS:
        for m in members:
            if m.folder_bucket == bucket_name and (m.name or "").strip():
                return m.name.strip()

    if bucket_name == "Season 00":
        stem = os.path.splitext(os.path.basename(current_relative_path))[0]
        # 本程序给这个桶写的文件名是 `{作品全名} - E01 [组][1080p]` 或 `{作品全名} [组][1080p]`
        stem = re.split(r"\s-\s[ES]\d", stem)[0].strip()
        lowered = stem.lower()
        matched = [
            m for m in members
            if (m.name or "").strip() and (m.name or "").strip().lower() in lowered
        ]
        if matched:
            return max(matched, key=lambda m: len(m.name.strip())).name.strip()

    return None


def resolve_landed_bgm_id(db: Session, current_relative_path: str) -> int | None:
    """反查某个已落地文件**真正属于家族里的哪一部**,拿不到返回None。

    为什么需要:季度编号会随算法改动或Bangumi新增家族成员而变化,而已经落地的文件
    不会自己跟着重排。实测案例——魔法少女奈叶 EXCEEDS 的第7、8集分处 Season 04 和
    Season 05:0.7.3 修好「不同演绎」误伤之后 A's 拿回了第二季,整个家族顺移一位,
    E07 是升级前落地的、E08 是升级后落地的。

    而扫描原本只校验"文件夹上的季号在不在合法集合里"——"04"确实合法(那是ViVid),
    于是原样采用,一条建议都提不出来。**要判断"这个文件是不是真属于这一季",
    必须知道它当初是按哪个Bangumi条目下载的。**

    走的是确定性链路,不做标题模糊匹配:原始种子名写的是繁体「奈葉」、Bangumi 存的是
    简体「奈叶」,差一个字,子串匹配必然落空(项目里也没有引入简繁转换)。

        RenamedFile.torrent_hash -> 这个种子提交时的条目

    单次下载记在 DownloadTask.bgm_id,RSS 记在 SubscriptionRule.bgm_id。
    升级前推送、两处都没有记录的旧种子返回 None,调用方保持现状、不猜。
    """
    # target_relative_path 历史上两种分隔符都存过(见_same_relpath),两种形态都查一次,
    # 不去动大小写(POSIX下大小写有意义,跟_same_relpath保持同一取向)。
    row = (
        db.query(models.RenamedFile)
        .filter(
            or_(
                models.RenamedFile.target_relative_path == _same_relpath(current_relative_path),
                models.RenamedFile.target_relative_path == _to_db_relpath(current_relative_path),
            )
        )
        .first()
    )
    if row is None or not row.torrent_hash:
        return None
    return _bgm_id_by_torrent_hash(db, row.torrent_hash)


def _bgm_id_by_torrent_hash(db: Session, torrent_hash: str) -> int | None:
    """种子哈希 -> 当初是按哪个Bangumi条目下载的。见resolve_landed_bgm_id的说明。"""
    from services.staging import resolve_torrent_season_bgm_id

    return resolve_torrent_season_bgm_id(db, torrent_hash, fallback=None)


def _landed_bgm_id_lookup(db: Session) -> dict[str, int]:
    """target_relative_path(归一化)-> 当初下载时选中的bgm_id。

    跟_source_file_name_lookup同一个模式:扫描前一次性建表,避免在每个文件上
    各查一遍库。反查不到来源的文件不会出现在这份表里,调用方据此保持现状。
    """
    lookup: dict[str, int] = {}
    for row in (
        db.query(models.RenamedFile)
        .filter(models.RenamedFile.target_relative_path.isnot(None),
                models.RenamedFile.status == "done")
        .all()
    ):
        if not row.torrent_hash:
            continue
        bgm_id = _bgm_id_by_torrent_hash(db, row.torrent_hash)
        if bgm_id:
            lookup[_same_relpath(row.target_relative_path)] = bgm_id
    return lookup


def _season_args_for_landed_file(
    db: Session,
    current_relative_path: str,
    family_root: int | None,
    season_table: dict[str, dict],
    landed_bgm_lookup: dict[str, int],
) -> dict | None:
    """按"这个文件当初是按哪个Bangumi条目下载的"算出它真正该用的季度参数,
    拿不到/不该改就返回None(调用方沿用文件夹上的季号,行为不变)。

    四道护栏,任何一条不满足都返回None——这个函数会导致文件在季度目录之间搬家,
    宁可不动也不能动错:
    1. 反查不到来源(手动拖进库的、单次下载的)——不猜;
    2. 反查到的条目**不属于这个文件夹的家族**(用户手动搬过文件/绑错了)——不越权;
    3. 这个条目在家族里没有季号(剧场版/OVA/旁支)——它压根不该待在Season NN桶里,
       那是另一类问题,交给别的分支,这里不掺和;
    4. 算出来的季号不在当前季度表里——数据不自洽,不动。
    """
    bgm_id = landed_bgm_lookup.get(_same_relpath(current_relative_path))
    if not bgm_id:
        return None

    row = (
        db.query(models.AnimeFamilyCache)
        .filter(models.AnimeFamilyCache.bgm_id == bgm_id)
        .first()
    )
    if row is None:
        return None
    if family_root is not None and row.source_bgm_id != family_root:
        return None
    if not row.season_ordinal or row.season_ordinal not in season_table:
        return None

    info = season_table[row.season_ordinal]
    return {
        "season_ordinal": row.season_ordinal,
        "platform": info["platform"],
        "episode_offset": info["episode_offset"],
        "season_total_eps": info["eps"],
    }


def _bucket_recompute_args(bucket_name: str, extra_buckets: set[str] | None = None) -> dict | None:
    """按扫盘桶名决定重算preview_rename_file要用的season_ordinal/platform等参数
    (不含season_hint,那个要逐文件解析,见_non_season_args/_resolve_work_title)。
    返回None代表这个桶不参与重算(未识别的兜底桶)。只处理不需要season_ordinal存在性
    校验的桶(剧场版/OVA/Other/Season 00);"Season NN"(NN!="00")桶由调用方
    (scan_rename_mismatches)单独处理,不走这个函数。

    电影/OVA桶显式把platform传成"剧场版"/"OVA"——不能指望文件名里还留着
    这类关键词(已经改过名的文件很可能已经不含"movie"/"OVA"这类词了),
    只有靠"这个文件本来就躺在这个桶目录下"这个既成事实反推分类,才能让
    classify_media_type()稳定走到正确分支。

    Other桶反而不强制platform,交给classify_media_type()按文件名内容自己判断
    (包括新加的[M##]剧场版编号识别)——这个桶天然是大杂烩,可能是真花絮,也可能是
    从没被本程序处理过、混进来的正片/电影/OVA,唯一能用的就是文件名内容本身。
    """
    if bucket_name in ("剧场版", "劇場版"):
        return _non_season_args(platform="剧场版")
    if bucket_name == "OVA":
        return _non_season_args(platform="OVA")
    # Season 00 和作品名目录是同一类内容("有bgm_id但算不出季号"),重算参数一样:
    # season_ordinal为空,platform交给classify_media_type按文件名判断。桶名不同
    # 只影响落地目录,而那是resolve_folder_bucket按作品名重新算出来的。
    if bucket_name in ("Other", "Season 00") or bucket_name in (extra_buckets or ()):
        return _non_season_args()
    return None


def _folder_torrent_hashes(db: Session, folder_name: str) -> set[str]:
    """这个库文件夹里的文件当初来自哪些种子——按已落地(target 在这个文件夹下)的
    RenamedFile 反查。给"整理失败、还躺在种子原始子目录里"的文件找权威来源用。"""
    prefix = folder_name.replace("\\", "/").rstrip("/") + "/"
    hashes: set[str] = set()
    for th, trp in db.query(
        models.RenamedFile.torrent_hash, models.RenamedFile.target_relative_path
    ).filter(
        models.RenamedFile.target_relative_path.isnot(None),
        models.RenamedFile.torrent_hash.isnot(None),
    ):
        if (trp or "").replace("\\", "/").startswith(prefix):
            hashes.add(th)
    return hashes


def _original_path_index(db: Session, torrent_hashes: set[str]) -> dict[str, "models.RenamedFile"]:
    """{种子内原始相对路径(归一化小写正斜杠) -> RenamedFile 行},含 status='failed' 的行。
    整理失败的文件还在种子原始目录结构里(_move_to_library 把整包搬进了番剧文件夹),
    磁盘相对路径 = 番剧文件夹名 + '/' + 这个 key,拿它能反查回权威的原始文件名。"""
    idx: dict[str, "models.RenamedFile"] = {}
    if not torrent_hashes:
        return idx
    for row in db.query(models.RenamedFile).filter(
        models.RenamedFile.torrent_hash.in_(torrent_hashes)
    ):
        key = (row.original_path or "").replace("\\", "/").strip("/").lower()
        if key:
            idx[key] = row
    return idx


def _member_season_ordinal(db: Session, bgm_id: int | None) -> str | None:
    """这个 bgm_id 在家族缓存里的 season_ordinal（"01"/"02"/…），拿不到返回 None。"""
    if not bgm_id:
        return None
    row = (
        db.query(models.AnimeFamilyCache)
        .filter(models.AnimeFamilyCache.bgm_id == bgm_id)
        .first()
    )
    return row.season_ordinal if row else None


async def scan_rename_mismatches(
    db: Session, only_folders: set[str] | None = None
) -> list[dict]:
    """核心检查:遍历每个已绑定bgm_id的LocalMedia文件夹,按当前改名规则重算每个
    视频文件"应该"落在哪,跟磁盘上实际路径不一致的记为一条改名建议。只读,不动
    文件也不写库。

    only_folders限定只检查这几个顶层文件夹(None=全库,即"修复媒体库"的行为)。
    给"调整归属搬完文件之后顺手重排这一个文件夹"用,避免为了改几个文件去扫全库、
    对每部番都发一轮Bangumi请求。纯粹是循环上的一层过滤,不改变任何重算逻辑。
    """
    library_root = get_library_root(db)
    if not library_root.exists():
        return []

    results: list[dict] = []
    medias = db.query(models.LocalMedia).filter(models.LocalMedia.bgm_id.isnot(None)).all()
    if only_folders is not None:
        medias = [m for m in medias if m.folder_name in only_folders]
    source_lookup = _source_file_name_lookup(db)
    landed_bgm_lookup = _landed_bgm_id_lookup(db)

    for media in medias:
        # 只有物理文件夹名严格符合当前"{标题} [bgm-{id}]"命名约定时才参与重算——
        # preview_rename_file内部会用build_anime_folder_name(anime_title, bgm_id)
        # 重新拼出anime_root,如果拼出来的顶层文件夹名跟磁盘上实际的folder_name不一致
        # (比如通过/library/match手动绑定、物理文件夹名从没改过),会导致提案变成
        # "把整个文件夹搬到一个新顶层目录",这已经超出"单个文件改名"的范畴,不安全,
        # 直接跳过整部番,不生成任何建议。
        folder_match = re.match(rf"^(.*)\s\[bgm-{media.bgm_id}\]$", media.folder_name)
        if not folder_match:
            continue
        anime_title = folder_match.group(1).strip()

        # 季度表要在扫目录**之前**解析:算不出季号的成员现在落在以作品名命名的
        # 目录里,而那些目录名只在AnimeFamilyCache.folder_bucket里,不查表的话
        # scan_local_folder_structure会把它们折叠成"Specials/Others"直接跳过。
        # 代价是"只有剧场版/OVA、没有真季"的文件夹也会解析一次家族(过去是懒加载),
        # 但同一家族在一次扫描内只解析一次,而且修复本来就是手动触发的全库操作。
        season_table = await _resolve_season_table(db, media.bgm_id)
        family_root = bgm_series_cache.cached_auto_root(db, media.bgm_id) or media.bgm_id
        extra_buckets = bgm_series_cache.family_work_title_buckets(db, family_root)

        anime_path = library_root / media.folder_name
        try:
            structure = scan_local_folder_structure(anime_path, library_root, extra_buckets)
        except OSError as e:
            # 目录已被手动删除(记录还没对账清掉)或暂时读不了：只跳过这一部。
            print(f"[REPAIR] 读取目录失败,跳过: {media.folder_name}: {e}")
            continue
        if not structure:
            continue
        all_rel_paths = _list_all_relpaths(anime_path, library_root)

        # 这部番本轮算出来的全部候选(两个子循环共用),先不急着判"撞车怎么办"——
        # 等两边都收集完,按rename_engine.resolve_collision_group统一判一次
        # (是版本关系就留高版本,不是就都保留、按内容补区分文字),见下面的处理。
        # 跟organize.py用的是同一个函数,保证"刚下载时整理的结果"和"修复媒体库
        # 重算的结果"互相印证,不会出现同一组文件两边算出不同答案的情况。
        media_candidates: list[dict] = []

        for bucket_name, episodes in structure.items():
            # "Specials/Others"是"认不出来"的兜底桶,不整体跳过——桶里个别文件可能
            # 查得到真实的landed bgm_id(典型:衍生新番刚被"调整归属"拆成独立一部,
            # 物理文件还留在旧的、现在已经不认识的子目录名下,比如"某暗部的少女共栖"
            # 这个目录名本身就是正确的作品名,只是它不在这部番自己家族的folder_bucket
            # 白名单里,扫描器认不出来、折叠进了这个桶)。这里不预先算bucket级的args,
            # 逐文件靠landed_bgm_lookup反查,查不到的文件维持原有的保守行为、各自跳过,
            # 不再因为桶名认不出就整桶放弃。
            is_rescue_bucket = bucket_name in _SKIPPED_BUCKETS
            if is_rescue_bucket:
                is_season_bucket = False
                args = None
                bucket_season_hint = None
            else:
                season_num = _parse_season_bucket(bucket_name)
                if season_num is not None and season_num != "00":
                    # "Season NN"桶(NN!="00"):不信任文件夹上的数字,拿这部番真实的季度表
                    # 校验/映射一次。
                    effective = _resolve_effective_season(season_num, season_table)
                    if effective is None:
                        continue  # 完全拿不到季度表(网络失败等),这一桶不动
                    info = season_table[effective]
                    args = {
                        "season_ordinal": effective,
                        "platform": info["platform"],
                        "episode_offset": info["episode_offset"],
                        "season_total_eps": info["eps"],
                    }
                    bucket_season_hint = info["name"]
                    is_season_bucket = True
                else:
                    is_season_bucket = False
                    args = _bucket_recompute_args(bucket_name, extra_buckets)
                    if args is None:
                        continue
                    bucket_season_hint = None  # 逐文件解析,见下面_resolve_work_title

            for ep in episodes:
                current_full_path = library_root / ep["rel_path"]
                if current_full_path.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue

                current_rel = str(current_full_path.relative_to(library_root)).replace("\\", "/")
                source_entry = source_lookup.get(_same_relpath(current_rel))
                if source_entry is None:
                    # 没有RenamedFile记录(用户手动拖进库、从未走过整理流程)——
                    # 没有权威的原始输入可用,不猜它该叫什么名字,直接跳过。
                    continue
                source_file_name, source_torrent_title = source_entry

                season_hint = bucket_season_hint
                file_args = args

                # 花絮被塞错桶的兜底(最高优先):原始文件名(权威输入)一看就是
                # NCOP/Preview/CM/[SP##] 这类花絮,却落在 Season NN / OVA 桶里
                # (典型:多季合集包整理时 [SPxx]/[Previewxx] 被误判成正片/OVA)。
                # 按原始名重新分类 → 走 Other 桶,不再受"这个文件躺在哪个桶下"误导。
                if (
                    bucket_name != "Other"
                    and rename_engine.classify_media_type(source_file_name) == "extra"
                ):
                    season_hint = None
                    file_args = _non_season_args()
                elif _is_work_title_bucket(bucket_name, extra_buckets):
                    # 这些桶的文件名靠"这一部作品自己的标题"拼,不是靠家族标题。
                    # 解析不出来就跳过这个文件——回退成anime_title会把副标题抹掉,
                    # 是不可逆的错误改名,宁可少提一条建议。
                    season_hint = _resolve_work_title(db, current_rel, family_root, bucket_name)
                    if season_hint is None:
                        continue
                elif is_season_bucket:
                    # "Season NN"桶:上面只校验了"这个季号合不合法",没校验"这个文件
                    # 是不是真属于这一季"。季号会随算法改动/Bangumi新增家族成员而变,
                    # 已落地的文件不会自己跟着重排,于是同一部番的相邻两集可能分处
                    # 两个季度目录(实测:魔法少女奈叶 EXCEEDS 的E07在Season 04、
                    # E08在Season 05,因为中间升级到0.7.3、A's拿回了第二季)。
                    # 这种情况文件夹上的季号本身是合法的(04是ViVid),扫描原本一条
                    # 建议都提不出来。所以这里再按"这个文件当初是按哪个条目下载的"
                    # 反查一次,反查得到就以它为准。
                    file_args = _season_args_for_landed_file(
                        db, current_rel, family_root, season_table, landed_bgm_lookup,
                    ) or args
                elif is_rescue_bucket:
                    # "Specials/Others"桶:没有bucket级的默认args(args在这里是None),
                    # 唯一的归位依据就是landed_bgm_lookup反查——查不到/查到的条目不在
                    # 这部番自己的家族里/算不出季号,都说明这个文件暂时没有权威依据,
                    # 维持现状不动,不要瞎猜(跟_season_args_for_landed_file自己的四道
                    # 护栏同一个态度)。
                    file_args = _season_args_for_landed_file(
                        db, current_rel, family_root, season_table, landed_bgm_lookup,
                    )
                    if file_args is None:
                        continue

                preview = rename_engine.preview_rename_file(
                    anime_title=anime_title,
                    file_name=source_file_name,
                    # 用当初落地时那个种子标题,不是文件名——否则合集包裸文件名
                    # 场景下会丢掉"[字幕组][分辨率]"后缀,算出跟落地结果不一样的名字。
                    torrent_title=source_torrent_title,
                    library_root=str(library_root),
                    bgm_id=media.bgm_id,
                    season_hint=season_hint,
                    season_ordinal=file_args["season_ordinal"],
                    platform=file_args["platform"],
                    episode_offset=file_args["episode_offset"],
                    season_total_eps=file_args["season_total_eps"],
                )
                target_full_path = preview.get("target_full_path")
                # 剧场版/OVA/花絮(extra)本来就不靠集数拼文件名,解析不出集数是正常的,
                # 不能拿"parsed_episode == ??"把它们拦下来(跟 organize._apply_organize_plan
                # 同一口径)。
                episode_required = preview.get("media_type") not in ("movie", "ova", "extra")
                if not target_full_path or (episode_required and preview.get("parsed_episode") == "??"):
                    continue
                if not _is_within(Path(target_full_path), library_root):
                    continue

                media_candidates.append({"current_relative_path": current_rel, "preview": preview})

        # ---- 孤儿正片回收:整理失败、还躺在种子原始子目录里的文件 ----
        # 典型:多季合集包(VCB「S1+S2」大合集)整理时,正片因为跟花絮撞目标路径全 failed,
        # _move_to_library 又把整个原始包搬进了番剧文件夹 → 真正片埋在
        # `<番剧>/[VCB-Studio] xxx/.../[01].mkv` 这类深层目录里,归 Specials/Others 桶被跳过。
        # 这里按 RenamedFile 的权威原始文件名重算,把它们提回 Season NN(按文件名自带的
        # anime_season 逐个定季,支持多季混合)。
        folder_prefix = media.folder_name.replace("\\", "/").rstrip("/") + "/"
        orig_idx = _original_path_index(db, _folder_torrent_hashes(db, media.folder_name))
        default_ord = _member_season_ordinal(db, media.bgm_id)
        # 用media_candidates(这部番本轮已经收集到的候选)判重,不是results——
        # 上面的桶循环现在只攒候选、还没写进results(撞车判定挪到两个循环都跑完
        # 之后统一做,见下面),这里判"有没有处理过"要看的是同一个来源。
        handled_current = {c["current_relative_path"] for c in media_candidates}
        for rel_path in all_rel_paths:
            if (library_root / rel_path).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if not rel_path.startswith(folder_prefix) or rel_path in handled_current:
                continue
            inner = rel_path[len(folder_prefix):]
            segs = inner.split("/")
            if len(segs) < 2:
                continue  # 直接堆在番剧根目录的,不在这一分支范围
            # 只处理"没落进任何已知正片桶"的深层文件——已知桶里的由上面的 bucket 循环负责。
            # 这里按目录名判断即可(不传 dir_path):名字认不出的目录不管被显示层提升成
            # "Season 01" 还是维持 "Specials/Others",下面都因为没有 RenamedFile 记录
            # 而跳过、不提改名建议,结果一致,没必要为此多走一遍盘。
            if (
                _bucket_name_for_subdir(segs[0], extra_buckets) not in _SKIPPED_BUCKETS
                and len(segs) == 2
            ):
                continue
            row = orig_idx.get(inner.lower())
            if row is None:
                continue  # 没有权威来源,不猜(可能是用户手动拖进来的原盘目录)

            basename = segs[-1]
            # SP/特典/花絮子目录里的、或文件名写着 S00 的,不往真季度桶塞——
            # season_ordinal 交空,让 preview_rename_file 按内容分流到 Season 00 / Other。
            in_specials_dir = any(
                s.strip().lower() in {"sp", "sps", "specials", "special", "extras",
                                      "extra", "scans", "scan", "cds", "cd", "bonus", "menu"}
                for s in segs[:-1]
            )
            file_ord = rename_engine.parse_file_season(basename)
            if file_ord == "00" or in_specials_dir:
                so = None
            else:
                file_ord = file_ord or default_ord
                so = (
                    bgm_series_cache.season_context_for_ordinal(
                        db, family_root, file_ord, anime_title
                    )
                    if file_ord
                    else None
                )
            preview = rename_engine.preview_rename_file(
                anime_title=anime_title,
                file_name=basename,
                torrent_title=basename,
                library_root=str(library_root),
                bgm_id=media.bgm_id,
                season_hint=(so["season_hint"] if so else anime_title),
                season_ordinal=(so["season_ordinal"] if so else None),
                platform=(so["platform"] if so else None),
                episode_offset=(so["episode_offset"] if so else 0),
                season_total_eps=(so["season_total_eps"] if so else None),
            )
            tfp = preview.get("target_full_path")
            if not tfp or not preview.get("relative_path"):
                continue
            episode_required = preview.get("media_type") not in ("movie", "ova", "extra")
            if episode_required and preview.get("parsed_episode") == "??":
                continue
            if not _is_within(Path(tfp), library_root):
                continue

            media_candidates.append({"current_relative_path": rel_path, "preview": preview})

        # ---- 两个循环都跑完了,这部番的候选收集齐了,统一判一次撞车 ----
        # 按target_full_path分组,交给resolve_collision_group(跟organize.py同一个
        # 函数):是版本关系就留高版本、低版本直接不提议;不是就都保留,补上区分文字。
        # 判断只看内容,不看这两个候选谁先被收集进来的。
        groups: dict[str, list[dict]] = {}
        for cand in media_candidates:
            groups.setdefault(cand["preview"]["target_full_path"], []).append(cand)

        resolved_candidates: list[dict] = []
        for group in groups.values():
            decisions = rename_engine.resolve_collision_group(
                [{"preview": c["preview"]} for c in group]
            )
            for cand, decision in zip(group, decisions):
                if decision["action"] == "superseded":
                    # 版本更低,被同批次内另一个更高版本取代——不提议,等同于
                    # 这个文件"不需要改名"(它本来就该被更高版本盖过去,只是
                    # 修复工具不碰文件,不会真的删它,维持现状,不提示)。
                    continue
                resolved_candidates.append({**cand, "preview": decision["preview"]})

        # 逐个落地检查:是否已经就是目标名(含消歧后缀的情形,幂等)、目标位置是否
        # 被别的文件占着。这一步要保留顺序依赖(occupant_being_moved要能看到同一批
        # 里"排在前面、确定会先搬走"的文件腾出来的位置),所以保持跟原来一样的
        # "边算边加进results"写法,不能并行/无序处理。
        for cand in resolved_candidates:
            current_rel = cand["current_relative_path"]
            preview = cand["preview"]
            current_full_path = library_root / current_rel
            proposed_path = Path(preview["target_full_path"])
            if _normcase(current_full_path) == _normcase(proposed_path):
                continue  # 已经是目标名(可能是之前跑过一次消歧后落地的),不用再提议

            proposed_rel = str(proposed_path.relative_to(library_root)).replace("\\", "/") \
                if _is_within(proposed_path, library_root) else None
            if proposed_rel is None:
                continue

            blocked = False
            block_reason = None
            key = _normcase(proposed_path)
            # 目标位置被占,但占用它的那个文件本身也在这次的搬走名单里(典型:合集包
            # 修复时,先把占着 S01E01 的预告片挪去 Other,S01E01 就腾出来给真正片了)
            # ——不算冲突,交给 apply_rename_fixes 按 results 顺序先挪占用者。
            occupant_being_moved = any(
                not r["blocked"] and _normcase(library_root / r["current_relative_path"]) == key
                for r in results
            )
            if (
                proposed_path.exists()
                and _normcase(proposed_path) != _normcase(current_full_path)
                and not occupant_being_moved
            ):
                blocked = True
                block_reason = "目标位置已存在另一个文件,为避免覆盖不自动处理"

            siblings = rename_engine.find_sibling_subtitles(current_rel, all_rel_paths)

            results.append({
                "folder_name": media.folder_name,
                "current_relative_path": current_rel,
                "proposed_relative_path": proposed_rel,
                "sibling_subtitles": siblings,
                "blocked": blocked,
                "block_reason": block_reason,
            })

    return results


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


async def scan_family_folder_merges(db: Session) -> list[dict]:
    """
    检测本地媒体库里,同一个Bangumi家族被拆成了多个顶层文件夹的情况——正常应该
    共享一个"{标题} [bgm-{系列根ID}]"文件夹,但偶发原因(比如services/rss_poller.py
    早期版本每轮轮询都重新查一次家族根节点,查询抖动时会误判出一个新的根,详见
    该文件的历史改动)会导致同一部番拆成两个独立的LocalMedia/顶层文件夹。

    对家族里每一个"副文件夹"(bgm_id != 家族根ID的那些),把它整个目录树下全部
    视频文件都当成"分错季了",重算它们在"主文件夹"(bgm_id == 家族根ID)下应该
    落到的路径,生成一批"跨文件夹合并"的改名建议——返回结构在scan_rename_mismatches
    的字段基础上加了move_type/source_folder/target_folder,前端可以按move_type分组
    展示。只读,不动文件也不写库(_resolve_season_table内部按需回填AnimeFamilyCache
    是幂等的缓存写入,不算破坏性操作)。

    家族根节点这一季本地找不到对应文件夹时,不知道该往哪合并,整组跳过——不去猜
    "拿集数最多的那个当主文件夹"这类启发式,宁可漏掉也不误合并。
    """
    import bangumi_family

    from services.bgm_series_cache import resolve_effective_root, resolve_tv_season_ordinal_cached

    library_root = get_library_root(db)
    if not library_root.exists():
        return []

    medias = db.query(models.LocalMedia).filter(models.LocalMedia.bgm_id.isnot(None)).all()
    if len(medias) < 2:
        return []

    source_lookup = _source_file_name_lookup(db)

    # bgm_id -> 家族根bgm_id,同一次扫描内存一下,避免同一个家族的每个成员都各自
    # 重新回溯一遍。
    root_cache: dict[int, int] = {}

    async def _resolve_root_with_retry(bgm_id: int) -> int:
        """resolve_root_subject_id本身是单次网络请求、没有重试,失败/抖动时会
        静默把当前bgm_id自己当成根节点——这里只在调用它的这一个点上加一层薄薄的
        重试(最多试2次),不改动这个函数本身,也不影响它在RSS轮询那边的调用方式
        (那边已经通过缓存main_bgm_id解决了同一个问题)。
        """
        for attempt in range(2):
            try:
                return await bangumi_family.resolve_root_subject_id(bgm_id)
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(1.5)
        return bgm_id

    async def _root_of(bgm_id: int) -> int:
        if bgm_id not in root_cache:
            # 优先查AnimeFamilyCache——这张表大概率已经被同一次"修复媒体库"扫描
            # 里更早跑过的scan_rename_mismatches(内部的_resolve_season_table)
            # 顺带填好了,直接用现成答案,零网络请求,不会被偶发的网络抖动带偏;
            # 只有真的没缓存过(这部番从没走过下载/改名流程)才现查。
            cached = (
                db.query(models.AnimeFamilyCache)
                .filter(models.AnimeFamilyCache.bgm_id == bgm_id)
                .first()
            )
            if cached:
                computed = cached.source_bgm_id
            else:
                computed = await _resolve_root_with_retry(bgm_id)
            # 用户手动拆出来/改过归属的,以用户的决定为准。拆成独立一部的会在这里
            # 拿到"自己就是自己的根",于是在下面的分组里自成一组、当自己的primary,
            # 不会再被提议合并回原家族——否则用户每点一次"修复媒体库"就被搬回去一次。
            root_cache[bgm_id] = resolve_effective_root(db, bgm_id, computed)
        return root_cache[bgm_id]

    groups: dict[int, list[models.LocalMedia]] = {}
    for media in medias:
        root_id = await _root_of(media.bgm_id)
        groups.setdefault(root_id, []).append(media)

    results: list[dict] = []
    for main_bgm_id, members in groups.items():
        if len(members) < 2:
            continue
        primary = next((m for m in members if m.bgm_id == main_bgm_id), None)
        if primary is None:
            continue  # 家族根这一季本地没有对应文件夹,不知道该合并到哪,跳过整组

        primary_match = re.match(rf"^(.*)\s\[bgm-{primary.bgm_id}\]$", primary.folder_name)
        if not primary_match:
            continue  # 主文件夹自己命名都不规范,不强行推算目标路径
        anime_title = primary_match.group(1).strip()

        season_table = await _resolve_season_table(db, main_bgm_id)

        for secondary in members:
            if secondary.id == primary.id:
                continue

            secondary_ordinal = await resolve_tv_season_ordinal_cached(
                db, secondary.bgm_id, main_bgm_id
            )
            info = season_table.get(secondary_ordinal) if secondary_ordinal else None
            args = {
                "season_ordinal": secondary_ordinal,
                "platform": info["platform"] if info else None,
                "season_hint": info["name"] if info else None,
                "episode_offset": info["episode_offset"] if info else 0,
                "season_total_eps": info["eps"] if info else None,
            }

            # 跟scan_rename_mismatches同一个道理:作品名目录不在扫描器的静态白名单里,
            # 不把家族的合法桶名传进去会被折叠成"Specials/Others"跳过。
            # season_table上面已经解析过,家族缓存这时是热的。
            extra_buckets = bgm_series_cache.family_work_title_buckets(db, main_bgm_id)

            secondary_path = library_root / secondary.folder_name
            try:
                structure = scan_local_folder_structure(secondary_path, library_root, extra_buckets)
            except OSError as e:
                print(f"[REPAIR] 读取目录失败,跳过: {secondary.folder_name}: {e}")
                continue
            if not structure:
                continue

            all_rel_paths = _list_all_relpaths(secondary_path, library_root)
            proposed_targets_seen: dict[str, str] = {}

            for bucket_name, eps in structure.items():
                for ep in eps:
                    current_full_path = library_root / ep["rel_path"]
                    if current_full_path.suffix.lower() not in VIDEO_EXTENSIONS:
                        continue

                    current_rel = str(current_full_path.relative_to(library_root)).replace("\\", "/")
                    source_entry = source_lookup.get(_same_relpath(current_rel))
                    if source_entry is None:
                        # 没有RenamedFile记录(用户手动拖进库、从未走过整理流程)——
                        # 没有权威的原始输入可用,不猜它该叫什么名字,直接跳过。
                        continue
                    source_file_name, source_torrent_title = source_entry

                    # 剧场版/OVA条目拿不到season_ordinal(它们本来就不是TV季),
                    # info必然是None,season_hint会塌缩成家族标题、抹掉副标题——
                    # 跟scan_rename_mismatches里同一个坑,同样按文件解析真实作品名,
                    # 解析不出来就跳过,不提这条建议。只对真正靠作品标题拼文件名的
                    # 桶设这道门槛,TV正片桶不受影响(它们用SxxExx编号,不看season_hint)。
                    season_hint = args["season_hint"]
                    if _is_work_title_bucket(bucket_name, extra_buckets):
                        season_hint = _resolve_work_title(
                            db, current_rel, main_bgm_id, bucket_name
                        )
                        if season_hint is None:
                            continue

                    preview = rename_engine.preview_rename_file(
                        anime_title=anime_title,
                        file_name=source_file_name,
                        # 同上:用落地时那个种子标题复现当初的输入。
                        torrent_title=source_torrent_title,
                        library_root=str(library_root),
                        bgm_id=main_bgm_id,
                        season_hint=season_hint,
                        season_ordinal=args["season_ordinal"],
                        platform=args["platform"],
                        episode_offset=args["episode_offset"],
                        season_total_eps=args["season_total_eps"],
                    )
                    target_full_path = preview.get("target_full_path")
                    if not target_full_path or preview.get("parsed_episode") == "??":
                        continue

                    proposed_path = Path(target_full_path)
                    if not _is_within(proposed_path, library_root):
                        continue

                    proposed_rel = str(proposed_path.relative_to(library_root)).replace("\\", "/")

                    blocked = False
                    block_reason = None
                    key = _normcase(proposed_path)
                    if proposed_path.exists():
                        blocked = True
                        block_reason = "目标位置已存在另一个文件,为避免覆盖不自动处理"
                    elif key in proposed_targets_seen:
                        blocked = True
                        block_reason = f"跟同一批次里的另一条改名建议目标冲突({proposed_targets_seen[key]})"
                    else:
                        proposed_targets_seen[key] = current_rel

                    siblings = rename_engine.find_sibling_subtitles(current_rel, all_rel_paths)

                    results.append({
                        "folder_name": secondary.folder_name,
                        "current_relative_path": current_rel,
                        "proposed_relative_path": proposed_rel,
                        "sibling_subtitles": siblings,
                        "blocked": blocked,
                        "block_reason": block_reason,
                        "move_type": "cross_folder_merge",
                        "source_folder": secondary.folder_name,
                        "target_folder": primary.folder_name,
                    })

    return results


async def apply_family_folder_merges(db: Session, selected_paths: set[str] | None) -> dict:
    """
    重新跑一次scan_family_folder_merges做TOCTOU防护,对选中且未被阻塞的条目执行
    跨文件夹搬家,复用apply_rename_fixes同一套"改完名同步RenamedFile路径+迁移
    PlaybackRecord"逻辑。额外多一步:某个副文件夹的文件全部搬空后,自动删掉这个
    空文件夹和对应的LocalMedia记录——不然这类bug产生的脏文件夹/脏记录永远没有
    入口能清理掉。

    不删除AnimeFolder/AnimeCatalog——前者是下载暂存目录记录,交给现有的
    scan_orphaned_records/apply_orphan_cleanup处理;后者只是缓存的番剧元数据,
    留着无害,而且subscription_rule.bgm_id可能还引用着它。
    """
    library_root = get_library_root(db)
    mismatches = await scan_family_folder_merges(db)

    rows_by_relpath = {
        _same_relpath(row.target_relative_path): row
        for row in db.query(models.RenamedFile)
        .filter(models.RenamedFile.target_relative_path.isnot(None))
        .all()
    }

    succeeded, skipped, failed = [], [], []
    touched_folders: set[str] = set()

    for item in mismatches:
        current_rel = item["current_relative_path"]
        if selected_paths is not None and current_rel not in selected_paths:
            continue
        if item["blocked"]:
            skipped.append({"path": current_rel, "reason": item["block_reason"]})
            continue

        try:
            move_media_file_with_sync(
                db, library_root, current_rel, item["proposed_relative_path"],
                item["sibling_subtitles"], rows_by_relpath,
            )
            db.commit()
            succeeded.append({"from": current_rel, "to": item["proposed_relative_path"]})
            touched_folders.add(item["source_folder"])
        except OSError as e:
            db.rollback()
            failed.append({"path": current_rel, "error": str(e)})

    removed_folders = []
    for folder_name in touched_folders:
        folder_path = library_root / folder_name
        if not folder_path.is_dir():
            continue
        has_any_file = any(p.is_file() for p in folder_path.rglob("*"))
        if has_any_file:
            continue  # 还有文件没搬完(部分选中/部分失败),不删
        shutil.rmtree(folder_path, ignore_errors=True)
        media = db.query(models.LocalMedia).filter(models.LocalMedia.folder_name == folder_name).first()
        if media:
            db.delete(media)
            db.commit()
        removed_folders.append(folder_name)

    if succeeded:
        from services.library_inventory import changed
        changed()
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed, "removed_folders": removed_folders}


def scan_orphaned_records(db: Session) -> dict:
    """孤儿数据检查(只读):RenamedFile的done记录/AnimeFolder的暂存目录,在磁盘上
    是否还能找到对应的文件/目录。LocalMedia的孤儿判断复用routers/library.py::
    scan_and_update_library里已有的"文件夹是否还在磁盘上"逻辑,这里不重复实现,
    调用方(apply阶段)直接调那个函数即可。
    """
    library_root = get_library_root(db)
    orphaned_renamed_files = []
    if library_root.exists():
        done_rows = db.query(models.RenamedFile).filter(models.RenamedFile.status == "done").all()
        for row in done_rows:
            if not row.target_relative_path:
                continue
            # 库里存的是反斜杠风格,POSIX(docker/linux)下Path不会把反斜杠当分隔符,
            # 整段会被当成一个带反斜杠的怪文件名 -> exists()恒为False -> 把好记录
            # 全判成孤儿删掉。这里先统一成当前平台的分隔符再判存在性。
            relative = row.target_relative_path.replace("\\", os.sep).replace("/", os.sep)
            full_path = library_root / relative
            if not full_path.exists():
                orphaned_renamed_files.append({
                    "id": row.id,
                    "torrent_hash": row.torrent_hash,
                    "target_relative_path": row.target_relative_path,
                })

    download_root = Path(get_setting(db, "download_root", config_store.DEFAULTS["download_root"]))
    orphaned_anime_folders = []
    if download_root.exists():
        for row in db.query(models.AnimeFolder).all():
            if not Path(row.staging_folder).exists():
                orphaned_anime_folders.append({"id": row.id, "staging_folder": row.staging_folder})

    return {
        "orphaned_renamed_files": orphaned_renamed_files,
        "orphaned_anime_folders": orphaned_anime_folders,
    }


def _migrate_playback_record(db: Session, old_relpath: str, new_relpath: str) -> None:
    """把这一集的观看标记跟着改名/搬家迁过去。

    PlaybackRecord是按(folder_name, filename)存的,而详情页判断"看过没有"是拿裸文件名
    去匹配的(见routers/library.py::get_anime_seasons_and_episodes里的watched_map)。
    改完名如果不迁这张表,记录行还在、但文件名对不上,这一集在界面上就变回"没看过"——
    行没删,等于白丢了观看进度。

    顶层文件夹也可能变:跨文件夹合并(apply_family_folder_merges)和媒体库里的
    拆分/合并归属(routers/library.py::regroup_*)都会把文件搬到另一个番剧文件夹下,
    这时候只改filename、不改folder_name,记录会留在一个即将被删掉的旧文件夹名下,
    等于观看进度照样丢。所以两段都要迁。
    """
    old_parts = old_relpath.split("/")
    new_parts = new_relpath.split("/")
    if len(old_parts) < 2 or len(new_parts) < 2:
        return
    old_folder, old_name = old_parts[0], old_parts[-1]
    new_folder, new_name = new_parts[0], new_parts[-1]
    if old_folder == new_folder and old_name == new_name:
        return

    rows = (
        db.query(models.PlaybackRecord)
        .filter(
            models.PlaybackRecord.folder_name.in_([old_folder, new_folder]),
            models.PlaybackRecord.filename.in_([old_name, new_name]),
        )
        .all()
    )
    old_row = next(
        (r for r in rows if r.folder_name == old_folder and r.filename == old_name), None
    )
    if old_row is None:
        return  # 这一集本来没被标记看过,不凭空插入新记录

    new_row = next(
        (r for r in rows if r.folder_name == new_folder and r.filename == new_name), None
    )
    if new_row is None:
        old_row.folder_name = new_folder
        old_row.filename = new_name
        return

    # 旧名和新名两条都存在(两集都标记过看过,改名后撞到同一个文件名):只能留一条,
    # 保留看得更晚的那个时间,否则会在同一个(folder_name, filename)上留下重复行。
    if (old_row.watched_at or datetime.min) > (new_row.watched_at or datetime.min):
        new_row.watched_at = old_row.watched_at
    db.delete(old_row)


def move_media_file_with_sync(
    db: Session,
    library_root: Path,
    current_rel: str,
    proposed_rel: str,
    sibling_subtitles: list[str] | None = None,
    rows_by_relpath: dict[str, "models.RenamedFile"] | None = None,
) -> None:
    """把一个视频文件(连同跟随的字幕)移动到新位置,并把四张表里指向它的路径一起改掉:
    RenamedFile.target_relative_path / PlaybackRecord / StandaloneMedia。

    顺序是先动文件、再写库:文件系统操作失败会直接抛OSError,这时候一个字都还没写进
    数据库,调用方rollback即可,不会出现"库里说搬好了、磁盘上没搬"的错位。
    本函数不commit,事务边界交给调用方(批量应用时是一个文件一提交)。

    rows_by_relpath是可选的RenamedFile预建索引——批量场景(apply_rename_fixes/
    apply_family_folder_merges)一次性建好复用,避免每个文件都全表扫一遍;
    单个文件的场景(媒体库里的拆分/合并)不传,内部按需查一次。

    抽出来给三处共用:apply_rename_fixes、apply_family_folder_merges,
    以及routers/library.py里的拆分/合并归属接口——原本前两处是逐行重复的同一段代码。
    """
    current_full = library_root / current_rel
    proposed_full = library_root / proposed_rel

    proposed_full.parent.mkdir(parents=True, exist_ok=True)
    video_stem = current_full.stem
    current_full.rename(proposed_full)

    for sub_rel in sibling_subtitles or []:
        sub_current = library_root / sub_rel
        if not sub_current.exists():
            continue
        # 字幕文件名 = 视频文件名主干 + 语言/格式后缀(比如"01.chs.ass"里的".chs.ass"),
        # 把这段后缀原样接到改名后的视频主干上。
        suffix = sub_current.name[len(video_stem):]
        sub_current.rename(proposed_full.with_name(proposed_full.stem + suffix))

    if rows_by_relpath is not None:
        row = rows_by_relpath.get(_same_relpath(current_rel))
    else:
        row = (
            db.query(models.RenamedFile)
            .filter(models.RenamedFile.target_relative_path.isnot(None))
            .filter(models.RenamedFile.target_relative_path.in_(
                [_same_relpath(current_rel), _to_db_relpath(current_rel)]
            ))
            .first()
        )
    if row is None:
        # 孤儿正片回收:文件此刻还在种子原始子目录里(target_relative_path 为空的
        # failed 行),按"种子内部原始相对路径"反查——current_rel 去掉番剧文件夹名那一段
        # 就是 RenamedFile.original_path。
        inner = _same_relpath(current_rel).split("/", 1)
        if len(inner) == 2:
            want = inner[1].lower()
            row = next(
                (
                    r
                    for r in db.query(models.RenamedFile).filter(
                        models.RenamedFile.original_path.isnot(None),
                        models.RenamedFile.target_relative_path.is_(None),
                    )
                    if (r.original_path or "").replace("\\", "/").strip("/").lower() == want
                ),
                None,
            )
    if row:
        row.target_relative_path = _to_db_relpath(proposed_rel)
        if row.status != "done":
            row.status = "done"
            row.error = None

    _migrate_playback_record(db, current_rel, proposed_rel)

    # 同步"剧场版模式"登记表:改名后旧 rel_path 会失效。
    # (本模块相对路径都是正斜杠,与 StandaloneMedia.rel_path 同格式)。
    new_rel = _same_relpath(proposed_rel)
    new_parts = new_rel.split("/")
    q = db.query(models.StandaloneMedia).filter(
        models.StandaloneMedia.rel_path == _same_relpath(current_rel)
    )
    # 文件被重分类成 extra 搬进 Other/杂项兜底桶 —— 已经不是剧场版/OVA,登记行整条删掉,
    # 不是把它的路径指进 Other 里、继续留在剧场版模式列表(实测:[SPxx] 特典早期误判成
    # OVA 登记,后来归 extra,这里只改路径没删,17 条脏行一直挂在《影之实力者》卡上)。
    if len(new_parts) >= 3 and new_parts[1] in ("Other", "Specials", "Others"):
        q.delete(synchronize_session=False)
    else:
        q.update(
            {
                models.StandaloneMedia.rel_path: new_rel,
                models.StandaloneMedia.filename: os.path.basename(new_rel),
                models.StandaloneMedia.library_folder: new_parts[0],
            },
            synchronize_session=False,
        )

    # 文件移动与观看记录迁移使用同一事务维护清单，无需修复后再遍历整部番剧。
    from services import library_inventory
    from routers.library import _rel_path_is_real_episode
    old_rel = _same_relpath(current_rel)
    source = db.query(models.LocalMedia).filter_by(folder_name=old_rel.split("/", 1)[0]).first()
    destination = db.query(models.LocalMedia).filter_by(folder_name=new_parts[0]).first()
    if source is not None:
        files = library_inventory.load(source)
        if files is not None:
            files.pop(old_rel, None)
            if destination is source:
                files[new_rel] = _rel_path_is_real_episode(db, source, new_rel)
            library_inventory.store(db, source, files)
    if destination is not None and destination is not source:
        files = library_inventory.load(destination)
        if files is not None:
            files[new_rel] = _rel_path_is_real_episode(db, destination, new_rel)
            library_inventory.store(db, destination, files)


async def apply_rename_fixes(
    db: Session, selected_paths: set[str] | None, only_folders: set[str] | None = None
) -> dict:
    """重新执行一次只读扫描(防止扫描和点击应用之间用户手动改动了文件的TOCTOU问题),
    对选中且未被阻塞的条目实际执行文件系统rename/move,成功后把对应的RenamedFile路径
    和PlaybackRecord观看标记一起同步过去(都在同一次commit里,保证"文件改名成功才写库")。

    selected_paths=None代表"这次扫出来的都应用";配合only_folders就是
    "只重排这几个文件夹、全部应用",给调整归属之后的自动重排用(见routers/library.py
    ::regroup_media)。被blocked的条目(目标已存在/同批撞车)照旧跳过,不会覆盖文件。
    """
    library_root = get_library_root(db)
    mismatches = await scan_rename_mismatches(db, only_folders=only_folders)

    # 一次性按"只统一分隔符"的key给RenamedFile建索引,供下面改完名后同步DB路径用
    # (不能直接用==比,原因见_same_relpath)。同一个归一化路径理论上只会有一行,
    # 真撞了以后来的覆盖前面的,跟get_current_version_at_target取最新版的取向一致。
    rows_by_relpath = {
        _same_relpath(row.target_relative_path): row
        for row in db.query(models.RenamedFile)
        .filter(models.RenamedFile.target_relative_path.isnot(None))
        .all()
    }

    succeeded, skipped, failed = [], [], []
    for item in mismatches:
        current_rel = item["current_relative_path"]
        if selected_paths is not None and current_rel not in selected_paths:
            continue
        if item["blocked"]:
            skipped.append({"path": current_rel, "reason": item["block_reason"]})
            continue

        try:
            move_media_file_with_sync(
                db, library_root, current_rel, item["proposed_relative_path"],
                item["sibling_subtitles"], rows_by_relpath,
            )
            db.commit()
            succeeded.append({"from": current_rel, "to": item["proposed_relative_path"]})
        except OSError as e:
            db.rollback()
            failed.append({"path": current_rel, "error": str(e)})

    # 搬完之后清理被掏空的中间目录(合集包那种 `番剧/[VCB-Studio] xxx/.../` 深层壳):
    # 只 rmdir 真正空的目录,非空(还留着 CDs/Scans 之类)的原样不动。
    _prune_empty_dirs(library_root, {s["from"] for s in succeeded})

    if succeeded:
        from services.library_inventory import changed
        changed()
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed}


def _prune_empty_dirs(library_root: Path, moved_from_rel_paths: set[str]) -> None:
    """把 moved_from 各文件曾经所在的目录链,自底向上逐级 rmdir(仅限空目录),
    到番剧文件夹那一层为止。失败(非空/权限)静默跳过。"""
    seen: set[Path] = set()
    for rel in moved_from_rel_paths:
        parts = rel.replace("\\", "/").split("/")
        # parts[0] 是番剧文件夹名,保底不删;从文件的父目录往上删到 parts[1]
        for depth in range(len(parts) - 1, 1, -1):
            d = library_root.joinpath(*parts[:depth])
            if d in seen:
                continue
            seen.add(d)
            try:
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass


def apply_orphan_cleanup(db: Session, categories: dict) -> dict:
    """执行孤儿数据清理:RenamedFile/AnimeFolder两张表按分类开关删除对应行。
    LocalMedia的清理直接复用routers/library.py::scan_and_update_library,由调用方
    (settings路由)另外调用,这里不重复。
    """
    orphans = scan_orphaned_records(db)
    result = {"removed_renamed_files": 0, "removed_anime_folders": 0}

    if categories.get("clean_renamed_files"):
        ids = [o["id"] for o in orphans["orphaned_renamed_files"]]
        if ids:
            db.query(models.RenamedFile).filter(models.RenamedFile.id.in_(ids)).delete(
                synchronize_session=False
            )
            result["removed_renamed_files"] = len(ids)

    if categories.get("clean_anime_folders"):
        ids = [o["id"] for o in orphans["orphaned_anime_folders"]]
        if ids:
            db.query(models.AnimeFolder).filter(models.AnimeFolder.id.in_(ids)).delete(
                synchronize_session=False
            )
            result["removed_anime_folders"] = len(ids)

    db.commit()
    return result
