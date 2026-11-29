import asyncio
from mcp import Client


def result_of(res) -> object:
    if res.structured_content is None:
        return "\n".join(c.text for c in res.content)
    return res.structured_content.get("result", res.structured_content)


async def main() -> None:
    async with Client("http://localhost:8000/mcp") as client:
        steps = [
            # open endi sahifa tinchlanguncha o'zi kutadi — fakultetlar darhol ko'rinishi kerak.
            ("open", {"url": "https://jadval.adu.uz"}),
            ("outline", {}),
            ("read", {"ref": 2, "max_chars": 300}),  # outline'dagi [ref=2] main — raqam bilan o'qish
            ("elements", {"limit": 20}),

            # fill hali kutmaydi, shuning uchun bu yerda sleep qoldi.
            ("fill", {"selector": "input[type=search]", "value": "2024"}),
            ("sleep", 2),
            ("outline", {}),
            ("elements", {"limit": 20}),
        ]

        for tool_name, args in steps:
            if tool_name == "sleep":
                print(f"\n... {args} soniya kutish")
                await asyncio.sleep(args)
                continue
            res = await client.call_tool(tool_name, args)
            print(f"\n[{tool_name}] {args}  is_error={res.is_error}")
            print(result_of(res))
            if res.is_error:
                return


asyncio.run(main())
