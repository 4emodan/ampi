# Connecting accounts

Some adapters may need your account at a site. You tell Ampi to connect it ("connect …"), in the private chat.
None does right now (Wolt, the first one, now works through its app on Ampi's phone instead: docs/DEVICE.md);
the steps below are what any such adapter gets:

1. Ampi runs `signin connect NAME`; you get an Approve button that says what the account will be used for.
2. Your phone shows a notification from Ampi; it opens the site's sign-in page in the app, with your Gmail address filled in and sent. If
   the site checks for bots, you answer it there: nothing here does that part or gets around it. (Phone out of reach, or an older app:
   you are told to open the page in any browser instead.)
3. You leave the link alone. ampi-tools takes it from your Gmail and signs in with it. You get a message when it is connected,
   or why it isn't.

`signin connections` says what is connected; `signin disconnect NAME` signs out there and forgets the login. When a site stops
accepting a login, you are asked once whether to connect it again (once more after a restart). A login
nobody used for a week is renewed by itself. While it waits for the mail, `signin disconnect NAME` stops it.

## What it does and doesn't

- Only the private chat may ask, and every connecting asks you (it can't be set to less).
- For 10 minutes, ampi-tools looks for mail from that site. A mail counts only if it came after Ampi asked (at most 10 minutes before your approval), has one sender at the
  site's domain, Gmail's own DMARC check passed for that domain, and it is addressed to your Gmail address alone (so nobody can pass on a
  link to their own account). An account at another address, forwarded to your Gmail, can't be connected this way. Exactly one link of the site's known form must be in it.
  Links elsewhere (click trackers) aren't followed: the message names where they lead, so the adapter can be adjusted.
- The link goes into one request, once. If the site refuses it, wants a captcha or a code from your phone: that is the end of it.
- Ampi doesn't get the link or the login from this. (It can read your mail, so it could read the link there, as any other mail. You
  approve and ask for the link yourself.)
- Switching off `signin`, `gmail`, the adapter or all changes on the dashboard also stops one that waits.
- The app's screen is the phone's own WebView in a process of its own, for the sites the app knows (`Sites.java`): the page
  stays on that site, what it loads is limited to its own servers and the captcha's (the first address of each request; redirects inside
  a request, web sockets and the like aren't seen), and it starts and ends without cookies. The server only names the account
  and the email; neither it nor Ampi sees the page. The app fills in that one field and presses that one button, once. Closed by mistake: the notification opens it again.
- The login is kept as long as it works, in a file only ampi-tools can read, like Gmail's. Someone with root on the server could use it.
- A restart of ampi-tools ends the waiting: then ask again.

## A new adapter

One entry in the app's `Sites.java` and one `Setup` in `src/ampi_tools/ops_connect.py`: its name, what it is used for, the site's sign-in page, the mail's domain and the form of
its link, and four functions: is it connected, sign in with the link's value, renew, one harmless read that needs the login, and sign out.
