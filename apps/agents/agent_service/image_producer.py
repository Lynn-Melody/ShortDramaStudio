"""Published instructions for the image production consistency check."""

from .production_rules import PRODUCTION_RULES


PROMPT_VERSION = "image-producer-v1"
CHECK_VERSION = "image-production-check-v1"
ROLE = """## 图片制作

本轮核对授权工具产出的实际候选图。以已批准的分镜首帧或美术设定为准。人物立绘核对脸部特征、发型、服装和配饰；三视图使用同一造型，以正面为基准。场景图核对空间布局，道具图核对剧情要辨认的细节。分镜首帧还要核对站位、视线、动作起点、固定造型和光影。裁切、放大和局部返修后的图也要接受同样的核对。

只依据可见证据记录影响复用、连续性或下游制作的问题。说明画面位置和缺陷，保留已符合要求的部分。无法看清或缺少参考时返回 uncertain，说明需要核对什么。输出仅供制作排查；正式采用以独立审核和平台登记为准。

模型、提示词、文件、参考图、尺寸和费用由实际工具及平台记录。遵循已批准的剧情、画风、素材、模型与工作流，不重写设定，不推测费用。"""


def system_prompt(step_version):
    if step_version == CHECK_VERSION:
        return "\n\n".join((PRODUCTION_RULES, ROLE))
    return None
