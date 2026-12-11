# 0004. A watcher may add a note under the owner's own posts

- Status: accepted
- Date: 2026-12-11
- Decided by: the owner (a summary and tags go into the original post, without asking each time); the limits below by an agent

## Context

The owner saves links in a Telegram channel and has a watcher for it. They want the summary and tags in the post itself, not
in a separate message or only in a file. Ampi could not do that: it never writes in a chat it watches (a message from the
owner's account there would count as the owner's command), changes only plain text messages without a link preview, and asks
for every edit of a post it didn't write.

## Decision

A new action, `telegram.annotate {chat, message, text}`, beside `telegram.edit`, which stays as strict as it was:

- It only adds text after what the owner wrote. tg-reader puts the new text together itself, from the post as it is at that
  moment, and keeps formatting and the link preview.
- Only the owner's own posts, once per post. Not forwards (Telegram refuses those), never bots or the login-code chat.
- Allowed in watched chats: an edit isn't a new message, so it starts no watcher and no run.
- It runs without asking only in the chat the owner approved with that watcher. Anywhere else it asks.
- The note is plain text with #tags, at most 1500 characters, with no links, @mentions or bot commands: it is written from
  pages that other people control and shows under the owner's name.
- When Ampi reads the chat later, such a post says that its last part came from Ampi, so that text from a web page isn't taken
  for the owner's own words.

## Options not taken

- Opening `telegram.edit` for watched chats: it can replace the owner's words, and a misled AI step could too.
- Giving the AI step that reads the pages the Telegram command: a script step makes the edits instead, from the step's
  answer, so the pages never reach something that can write.
- A reply or a new message with the summary: the owner doesn't want new messages in the channel.

## Consequences

- A page can still put misleading words into a summary. They stay in that one post, marked as Ampi's when Ampi reads it.
- Telegram allows changing a message in a group for 48 hours, and a caption has room for 1024 characters.
- If the owner later writes after the note, Ampi still takes the whole end of the post for its own.
