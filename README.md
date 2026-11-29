# Browser & MCP Server

A Python library to control a shared web browser either directly via script or remotely using a Model Context Protocol (MCP) server.

## Quickstart: Direct Usage

Use the browser directly in Python:

```python
from browser import Browser, run

def main(browser: Browser) -> None:
    page = browser.open("https://jadval.adu.uz")
    print("Title:", page.title)
    print("Content:", browser.text)

if __name__ == "__main__":
    run(main)
```

## Running the Server

Start the MCP server over HTTP:

```bash
python server.py --host 127.0.0.1 --port 8000
```

### CLI Arguments

| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `--show` | flag | off | Display the browser UI window |
| `--session` | flag | off | Save cookies and session state |
| `--host` | `str` | `127.0.0.1` | HTTP server host address |
| `--port` | `int` | `8000` | HTTP server port number |

## Available MCP Tools

* **Navigation**: `open`, `page`, `back`, `forward`, `reload`
* **Exploring**: `outline`, `search`, `elements`
* **Reading**: `read`, `extract`, `links`, `attribute`, `html`
* **Interaction**: `click`, `fill`, `select`, `press`, `submit`, `scroll`, `wait`

### Targeting an element

Tools that act on an element take exactly one of three parameters:

* `ref` — the number shown as `[ref=N]` by `outline`, `search` or `elements`: `click(ref=9)` (valid until the page changes)
* `text` — visible text, case-insensitive; also matches placeholder and aria-label: `click(text="Log in")`
* `selector` — a CSS selector: `click(selector="button[type='submit']")`

Text typed by `fill` and the option chosen by `select` go in `value`: `fill(ref=7, value="2024")`.

### Saving context

Agents should not read whole pages. The intended flow is:

```
open → outline / search → read(ref=N) → click / fill / press
```

Long results from `read` and `html` are paged (`max_chars`, default 3000):
the end of the result shows the `offset` to pass for the next part.

## Testing

Start the server, then run the test client in another terminal:

```bash
uv run server.py
uv run test/test.py
```

It opens https://jadval.adu.uz and prints what `outline` and `elements` return.

## Client Example

Control the server programmatically using the MCP client:

```python
import asyncio
from mcp import Client

async def main() -> None:
    async with Client("http://localhost:8000/mcp") as client:
        # Navigate and wait for form
        await client.call_tool("open", {"url": "https://adekvatserver.ru/stats?server=4"})
        await client.call_tool("wait", {"selector": "#search_stats", "timeout": 15.0})
        
        # Fill search input and click submit
        await client.call_tool("fill", {"selector": "#search_stats", "value": "salokhiddinov", "clear": True})
        await client.call_tool("click", {"selector": "button[type='submit']", "navigates": False})
        
        # Wait for results table and read its text
        await client.call_tool("wait", {"selector": "table", "timeout": 15.0})
        result = await client.call_tool("read", {"selector": "table"})
        
        print("Scraped Data:", result.content)

asyncio.run(main())
```