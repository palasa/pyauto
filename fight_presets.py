"""内置界面预设：把实际在用的整套挂机配置集中写在这里，界面第一行下拉直接选用。

预设覆盖界面上“开始执行”按钮以上的全部设置（第一~三页）：
编辑、选中后会把编队、角色名、走动模式、坐标/路线、安全血魔、结算跳过、随机传送、定时丢卡
全部填进界面（字段缺省时用界面默认值），填完仍可手动改（改了等同于自定义）。
新增一套预设时在这里加一项即可，界面的预设下拉会自动出现（自定义项由界面自己补）。

字段说明：
    preset            编队方式名称，必须是 auto_fight_anywhere.PARTY_PRESETS 里的键
    names             角色名列表，顺序即分组成员顺序（每队第一个是队长）
    mode              fight_core.MODE_CENTER 中心点模式 / fight_core.MODE_ROUTE 路线模式
    center            中心点 (东, 南)
    range             中心点模式的行走范围 1~10
    route             路线模式坐标点 [(东, 南), ...]，按 A→B→C→D→A 循环
    shake             路线模式是否开启抖动走位
    shake_range       抖动数值 1~5 格
    hp_safe/mp_safe   安全血魔，低于该值暂停本组（0 表示不检查）
    skip_settle       是否点击中心点跳过结算画面
    skip_every        每几次战斗为一轮
    skip_times        每轮里点击跳过几次，其余等结算自动消失
    teleport          该挂机点是否有随机传送
    teleport_handle   被传送后 auto 自动走回原位置 / manual 暂停等人工
    walk_back_plan    被传送后走回原位置的方案：魔大/坎村/砍猪/沙滩/石尼亚
    discard           定时丢卡是否默认开启
    discard_first     首次丢卡时间（分钟）
    discard_interval  丢卡间隔（分钟）
"""

import json
from pathlib import Path

import fight_core as core

# 用户自己保存的预设（界面「保存为预设」写这里），和内置预设分开放，互不覆盖
USER_PRESET_FILE = Path(__file__).resolve().with_name("fight_presets_user.json")

# “坎村1”这套配置取自实际运行界面
BUILTIN_PRESETS = {
    "坎村1": {
        "preset": "3人组1队 × 2队（6窗口）",
        "names": ["申留真", "李彩领", "青葉モカ", "Lia", "申侑娜", "上原ひまり"],
        "mode": core.MODE_ROUTE,
        "center": (20, 31),
        "range": 4,
        "route": [(23, 36), (15, 36), (15, 23), (23, 23)],
        "shake": False,
        "shake_range": 1,
        "hp_safe": 100,
        "mp_safe": 80,
        "skip_settle": True,
        "skip_every": 10,
        "skip_times": 5,
        "teleport": False,
        "teleport_handle": core.TELEPORT_AUTO,
        "walk_back_plan": "坎村",
        "discard": False,
        "discard_first": 10,
        "discard_interval": 5,
    },
}


def _to_json(data) -> dict:
    """把预设里的坐标元组转成 JSON 能存的列表（其余字段原样保留）。"""
    out = dict(data)
    if "center" in out:
        out["center"] = list(out["center"])
    if "route" in out:
        out["route"] = [list(point) for point in out["route"]]
    return out


def _from_json(data) -> dict:
    """读回来时把坐标列表还原成元组，保证和界面/核心代码的类型一致。"""
    out = dict(data)
    center = out.get("center")
    if isinstance(center, (list, tuple)) and len(center) == 2:
        out["center"] = (int(center[0]), int(center[1]))
    route = out.get("route") or []
    out["route"] = [(int(point[0]), int(point[1])) for point in route
                    if isinstance(point, (list, tuple)) and len(point) == 2]
    return out


def load_user_presets(path=None) -> dict:
    """读取用户保存的预设；文件不存在或内容坏了都返回空字典，不影响界面启动。"""
    path = Path(path) if path is not None else USER_PRESET_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    presets = {}
    for name, data in raw.items():
        if isinstance(name, str) and isinstance(data, dict):
            presets[name] = _from_json(data)
    return presets


def save_user_preset(name, data, path=None) -> None:
    """把一套设置存成用户预设（同名覆盖），写到 fight_presets_user.json。"""
    path = Path(path) if path is not None else USER_PRESET_FILE
    presets = load_user_presets(path)
    presets[name] = dict(data)
    payload = {key: _to_json(value) for key, value in presets.items()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def get_preset(name, path=None):
    """按名字取预设：先找内置，再找用户保存的；都没有返回 None。"""
    if name in BUILTIN_PRESETS:
        return BUILTIN_PRESETS[name]
    return load_user_presets(path).get(name)


def preset_names(path=None) -> tuple:
    """界面下拉的预设名：内置在前，用户保存的在后。"""
    return tuple(BUILTIN_PRESETS.keys()) + tuple(load_user_presets(path).keys())
