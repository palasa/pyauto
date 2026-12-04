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
    hp_safe/mp_safe   生命安全值 / 最低魔法，低于它按设置补料理或暂停本组（0 表示不检查）
    mp_refill         补魔魔法：自动吃料理时把魔法低于它的人全补一遍（0 表示同最低魔法）
    locate_every      每几次战斗重新定位一次（0 表示不重新定位，只在路线端点强制定位；1~10）
    locate_mode       重新定位时怎么过结算：wait 等它消失 / click 点击窗口中央跳过
    route_tolerance   判定到达路线端点的容差（1~3 格）
    center_miss_limit 中心点模式连续几次走位没进战斗就强制定位并回中心点（1~5）
    teleport          该挂机点是否有随机传送
    teleport_handle   被传送后 auto 自动走回原位置 / manual 暂停等人工
    walk_back_plan    被传送后走回原位置的方案：魔大/坎村/砍猪/沙滩/石尼亚
    discard           丢卡是否默认开启
    discard_mode      丢卡方案：timer 定时 / battles 指定次数
    discard_first     首次丢卡时间（分钟，定时方案用）
    discard_interval  丢卡间隔（分钟，定时方案用）
    discard_battles   每打多少场战斗丢一次卡（指定次数方案用）
    auto_food         是否自动吃料理（血魔低于安全值时先补魔法）
    food_holder       料理放在哪个角色的背包里
    auto_potion       是否自动喝血瓶
    potion_holder     血瓶放在哪个角色的背包里
    stack_every       每个角色每打满几场战斗就叠一次水晶碎片（0 表示不自动叠）
"""

import json
from pathlib import Path

import fight_core as core

# 用户自己保存的预设（界面「保存为预设」写这里），和内置预设分开放，互不覆盖
USER_PRESET_FILE = Path(__file__).resolve().with_name("fight_presets_user.json")

# 内置预设：默认就是「海底一楼」（角色名用「角色一~角色六」占位，界面上再从已开窗口里挑真实角色）
BUILTIN_PRESETS = {
    "海底一楼": {
        "preset": "5人组1队（5窗口）",
        "names": ["角色一", "角色二", "角色三", "角色四", "角色五", "角色六"],
        "mode": core.MODE_ROUTE,
        "center": (20, 31),
        "range": 4,
        "route": [(21, 7), (21, 22)],
        "shake": False,
        "shake_range": 1,
        "hp_safe": 100,
        "mp_safe": 30,
        "mp_refill": 0,
        "locate_every": 10,
        "locate_mode": core.LOCATE_MODE,
        "route_tolerance": core.ROUTE_REACH_TOLERANCE,
        "center_miss_limit": core.CENTER_MISS_LIMIT,
        "teleport": False,
        "teleport_handle": core.TELEPORT_AUTO,
        "walk_back_plan": "坎村",
        "discard": False,
        "discard_mode": "timer",
        "discard_first": 10,
        "discard_interval": 5,
        "discard_battles": 20,
        "auto_food": False,
        "food_holder": "",
        "auto_potion": False,
        "potion_holder": "",
        "stack_every": 0,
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
    # 补魔魔法是老预设里没有的新字段：缺了就按 0（等于最低魔法）处理，坏值也不让界面起不来
    try:
        out["mp_refill"] = max(0, int(out.get("mp_refill", 0)))
    except (TypeError, ValueError):
        out["mp_refill"] = 0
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


def delete_user_preset(name, path=None) -> bool:
    """删掉一个用户保存的预设；内置预设不允许删。

    :return: True 表示文件里确实有这条并已删除；False 表示不存在（内置/拼错）
    """
    if name in BUILTIN_PRESETS:
        return False
    path = Path(path) if path is not None else USER_PRESET_FILE
    presets = load_user_presets(path)
    if name not in presets:
        return False
    presets.pop(name, None)
    payload = {key: _to_json(value) for key, value in presets.items()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def preset_names(path=None) -> tuple:
    """界面下拉的预设名：内置在前，用户保存的在后（与内置同名的用户预设不再重复列出）。"""
    user_names = [name for name in load_user_presets(path).keys() if name not in BUILTIN_PRESETS]
    return tuple(BUILTIN_PRESETS.keys()) + tuple(user_names)
