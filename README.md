# BPS HOST - Telegram Bot Hosting Panel

Features: access-code gate, user login/register, Free + Premium plans (admin sets bots / storage / RAM / price / validity),
file upload + ZIP + GitHub deploy, file editor, start command, command runner, live logs, auto-restart, admin settings.

## Render pe deploy
1. Ye folder GitHub repo me push karo.
2. Render > New > Blueprint > repo select (render.yaml use hoga).
3. ENV set karo: ACCESS_CODE, ADMIN_USER, ADMIN_PASS.
4. Deploy ke baad site kholo > Access code > admin login > /admin/plans aur /admin/settings se plans set karo.

Note: bots 24/7 tabhi chalenge jab Render service paid ho (free service 15 min idle pe so jati hai) aur disk (/var/data) laga ho.
