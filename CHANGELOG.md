# Changelog

## 1.1.1

A Personyze placeholder can now be limited to some pages, or point at a different element on different
pages. Which of its places is right for a page is decided in the browser.

- **Fixed:** with server-side injection, content for such a placeholder went to its first place on every
  page that has that element. It is now left to the browser tag, and the injection report says why.
- Nothing changes for a placeholder with one place that shows on every page, and there is nothing to change
  in your code.

If you use server-side injection, update before you limit a placeholder to some pages or give it a
second place. The browser tag has to be on the page (`tracker=True`, or `PERSONYZE_TRACKER = True` in
Django settings, puts it there): without it, content for such a placeholder is not shown, and it is not
put in another of the action's placeholders instead.
