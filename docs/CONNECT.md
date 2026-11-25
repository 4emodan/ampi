# Connecting accounts

Some adapters need your account at a site. You tell Ampi to connect it ("connect Wolt"), in the private chat:

1. Ampi runs `signin connect wolt`; you get an Approve button that says what the account will be used for.
2. You open the site's sign-in page in your own browser, enter your email, and let the site send its sign-in link. Any check for
   bots is there, and yours: nothing here does that part or gets around it.
3. You leave the link alone. ampi-tools takes it from your Gmail and signs in with it. You get a message when it is connected,
   or why it isn't.

`signin connections` says what is connected; `signin disconnect wolt` signs out there and forgets the login. When a site stops
accepting a login, you get one message (one more after a restart). While it waits for the mail, `signin disconnect wolt` stops it.

## What it does and doesn't

- Only the private chat may ask, and every connecting asks you (it can't be set to less).
- For 10 minutes, ampi-tools looks for mail from that site. A mail counts only if it came after your approval, has one sender at the
  site's domain, Gmail's own DMARC check passed for that domain, and it is addressed to your Gmail address alone (so nobody can pass on a
  link to their own account). An account at another address, forwarded to your Gmail, can't be connected this way. Exactly one link of the site's known form must be in it.
  Links elsewhere (click trackers) aren't followed: the message names where they lead, so the adapter can be adjusted.
- The link goes into one request, once. If the site refuses it, wants a captcha or a code from your phone: that is the end of it.
- Ampi doesn't get the link or the login from this. (It can read your mail, so it could read the link there, as any other mail. You
  approve and ask for the link yourself.)
- Switching off `signin`, `gmail`, `wolt` or all changes on the dashboard also stops one that waits.
- The login is kept as long as it works, in a file only ampi-tools can read, like Gmail's. Someone with root on the server could use it.
- A restart of ampi-tools ends the waiting: then ask again.

## A new adapter

One `Setup` in `src/ampi_tools/ops_connect.py`: its name, what it is used for, the site's sign-in page, the mail's domain and the form of
its link, and four functions: is it connected, sign in with the link's value, one harmless read that needs the login, and sign out.
