"""Shared fixed translation instructions for preflight and dispatch."""


def translation_system_prompt(target_language: str, base_prompt: str, glossary_prompt: str) -> str:
    parts = [part.strip() for part in (base_prompt, glossary_prompt) if part.strip()]
    parts.append(
        f"将用户文本翻译为{target_language}。保留每个 [LINE_XXX] 标记，"
        "逐行对应输出，除译文外不要添加说明。"
    )
    return "\n\n".join(parts)


def hunyuan_user_prompt(target_language: str, batch_content: str) -> str:
    return f"将以下文本翻译为{target_language}：\n{batch_content}"
