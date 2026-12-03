import re

# A mention in a chat message request: "@{" + the participant's uuid + "}". The uuid has no braces, whitespace or
# quotes, so text like '{"key": "@{"}' isn't taken for a mention. zoom_web_chromedriver_page.js uses the same pattern.
CHAT_MENTION_PATTERN = re.compile(r"""@\{([^{}\s"']+)\}""")


def replace_chat_mentions_with_names(text, get_participant_name):
    """Replace each @{participant uuid} with "@" and the participant's name, for platforms without native chat mentions.

    get_participant_name takes a participant uuid and returns the name, or None when the participant is unknown.
    A mention of an unknown participant is left as written.
    """

    def replace(match):
        name = get_participant_name(match.group(1))
        return f"@{name}" if name else match.group(0)

    return CHAT_MENTION_PATTERN.sub(replace, text)
