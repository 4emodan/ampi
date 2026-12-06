"""/dashboard: the owner's private chat only, and the link never reaches the chat logs."""

from test_bot import CHAT, OWNER, msg, run, setup  # noqa: F401 (fixture)

from assistant_bridge.info_ui import InfoUI


def test_link_only_in_the_private_chat(setup, tmp_path):  # noqa: F811
    bot, api, runner, _ = setup()
    asked, sent = [], []

    async def ask(socket, req, timeout=None):
        asked.append(req["cmd"])
        return {"ok": True, "url": "https://192.0.2.1/ampi/login?k=SECRET"}

    async def send(chat_id, text, thread_id=None, parse_mode=None):
        sent.append((chat_id, text))
        return {"message_id": 1}

    api.send_message = send
    bot.info_ui = InfoUI(bot, "x", ask)
    run(bot.handle_message(msg("/dashboard")))
    assert asked == ["web.link"] and any("SECRET" in t for _, t in sent)
    run(bot.handle_message(msg("/dashboard off")))
    assert asked[-1] == "web.out"
    assert not runner.calls
    for p in bot.profile.workspace.rglob("*"):
        assert not p.is_file() or "SECRET" not in p.read_text(encoding="utf-8", errors="ignore")


def test_every_link_form_loses_its_key_at_the_same_length(setup):  # noqa: F811
    from assistant_bridge.bot import DASH_KEY
    k = "aB3_-" * 8 + "xyz"
    for form, want in ((f"#k={k}", "#k="), (f"?k={k}", "?k="), (f"&k={k}", "&k=")):
        text = f"see https://h/ampi/login{form} ok k={k[:5]} #k=short"
        out = DASH_KEY.sub(r"\1k=" + "x" * 43, text)
        assert k not in out and want + "x" * 43 in out and len(out) == len(text)
        assert out.endswith(" ok k=" + k[:5] + " #k=short")
    assert DASH_KEY.sub("Z", "nothing here k=" + k) == "nothing here k=" + k


def test_a_link_sent_back_or_quoted_loses_its_key(setup):  # noqa: F811
    bot, api, runner, _ = setup()
    key = "k" * 43
    run(bot.handle_message(msg(f"why https://192.0.2.1/ampi/#k={key}?", reply_to_message={"text": f"link #k={key}"})))
    assert key not in runner.calls[0]["prompt"] and "#k=xxx" in runner.calls[0]["prompt"]
    run(bot.handle_message(msg(f"again https://192.0.2.1/ampi/login?k={key}")))
    assert key not in runner.calls[1]["prompt"] and "?k=" + "x" * 43 in runner.calls[1]["prompt"]
