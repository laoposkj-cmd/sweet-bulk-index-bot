
async def inspect_url(url, user_agent=NORMAL_UA):
    result = {
        "code": None,
        "robots": "UNKNOWN",
        "noindex": "UNKNOWN",
        "canonical": "not found",
        "error": ""
    }

    if not valid_url(url):
        result["error"] = "Invalid or non-public URL"
        return result

    try:
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

        if not valid_url(robots_url):
            result["robots"] = "UNKNOWN - robots URL invalid"
        else:
            async with httpx.AsyncClient(
                timeout=15,
                follow_redirects=False,
                headers={"User-Agent": NORMAL_UA}
            ) as client:
                rr = await client.get(robots_url)

            if rr.status_code == 404:
                result["robots"] = "ALLOWED - robots.txt not found"
            elif rr.status_code == 200:
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse(rr.text.splitlines())

                if parser.can_fetch("Googlebot", url):
                    result["robots"] = "ALLOWED"
                else:
                    result["robots"] = "DISALLOWED"
            else:
                result["robots"] = (
                    f"UNKNOWN - robots.txt HTTP {rr.status_code}"
                )

        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=False,
            headers={"User-Agent": user_agent}
        ) as client:
            response = await client.get(url)

        result["code"] = response.status_code
        html = response.text[:1000000]
        lower = html.lower()

        x_robots = response.headers.get("X-Robots-Tag", "")
        if "noindex" in x_robots.lower():
            result["noindex"] = "NOINDEX in X-Robots-Tag"
        elif re.search(
            r'<meta\b(?=[^>]*\bname=["\'](?:robots|googlebot)["\'])'
            r'(?=[^>]*\bcontent=["\'][^"\']*noindex)[^>]*>',
            lower
        ):
            result["noindex"] = "NOINDEX in meta tag"
        else:
            result["noindex"] = "No noindex found in scanned HTML"

        match = re.search(
            r'<link\b(?=[^>]*\brel=["\']canonical["\'])'
            r'(?=[^>]*\bhref=["\']([^"\']+))[^>]*>',
            html,
            re.I
        )

        if match:
            result["canonical"] = match.group(1)

    except Exception as exc:
        result["error"] = type(exc).__name__

    return result
