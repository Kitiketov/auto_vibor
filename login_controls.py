import re
from urllib.parse import urlsplit


LOGIN_HOST = "id.x5.ru"

PROJECT = r"""() => {
    const shown = el => {
        const rect = el.getBoundingClientRect();
        return rect.width && rect.height && getComputedStyle(el).visibility === 'visible';
    };
    const text = el => (el?.getAttribute('aria-label') || el?.innerText || '').trim().replace(/\s+/g,' ');
    const root = document.querySelector('main') || document.body;
    const body = root.innerText || '';
    const id = (el, value) => (el.dataset.x5MobileId = value, value);
    const fields = [];
    for (const el of root.querySelectorAll('input')) {
        if (!shown(el) || el.readOnly || el.disabled || !['text','tel','number','password'].includes(el.type)) continue;
        const hint = [el.name, el.id, el.placeholder, el.autocomplete, el.getAttribute('aria-label'),
            ...Array.from(el.labels || [], label => text(label))].join(' ');
        let kind;
        if (/one-time-code|\botp\b|\bpin\b|code|код|sms/i.test(hint) || el.maxLength === 1) kind = 'code';
        else if (/mobile_phone|phone|телефон|\+7/i.test(hint) || el.autocomplete === 'tel' || el.type === 'tel') kind = 'phone';
        else if (/код (?:из|в)|введите код|одноразов/i.test(body) && /numeric|number|tel/.test(el.inputMode + el.type)) kind = 'code';
        else if (el.type === 'password' && /пароль|password/i.test(body + hint)) kind = 'password';
        if (kind) fields.push({id:id(el,'f'+fields.length), kind, max:el.maxLength, masked:el.type === 'password'});
    }
    const buttons = [];
    for (const el of root.querySelectorAll('button, a, [role=button], input[type=submit]')) {
        if (!shown(el)) continue;
        const label = text(el) || (el.type === 'submit' ? el.value : '');
        if (!/^(?:войти|далее|дальше|продолжить(?: вход)?|назад|подтвердить(?: вход| номер| код)?|(?:получить|прислать|отправить|запросить|ввести) (?:новый )?(?:(?:смс|sms)[- ]?)?код(?: (?:повторно|(?:по|в|из) (?:смс|sms)))?|(?:отправить|получить) (?:смс|sms)(?: повторно)?|(?:войти|подтвердить(?: вход)?) (?:по|через) (?:смс|sms|паролю|коду(?: из (?:смс|sms))?)|(?:выбрать )?другой способ(?: входа)?|не приш[её]л код\??|повторить(?: отправку)?|запросить звонок|изменить номер(?: телефона)?|смс|sms|код (?:в|из|по) (?:смс|sms)|подтвердить в приложении)$/i.test(label)) continue;
        buttons.push({id:id(el,'b'+buttons.length), label, enabled:!el.matches(':disabled,[aria-disabled=true]'),
            submit:el.tagName !== 'A' && el.type === 'submit'});
    }
    const calls = [];
    if (/позвоните|позвонить|подтвердите вход/i.test(body)) {
        for (const link of root.querySelectorAll('a[href^="tel:"]')) {
            if (!shown(link)) continue;
            const number = link.getAttribute('href').slice(4).replace(/[ ()-]/g, '');
            if (/^\+?[0-9]{7,15}$/.test(number) && !calls.includes(number)) calls.push(number);
        }
    }
    const messages = body.split(/\n+/).map(line => line.trim()).filter(line =>
        line.length <= 180 && /подтверд|введите|код|проверь|звон|подожд|отправ|попробуй|ошиб|неверн|ист[её]к|ещ[её]|приложени/i.test(line)
    ).slice(0,6);
    const awaitingCall = /проверяем.{0,70}звон|проверяем[^\n]*с вашего номера|ожидаем.{0,45}звон/i.test(body.replace(/\s+/g,' '));
    return {fields,buttons,messages,calls,awaitingCall};
}"""


def describe_login(page):
    if urlsplit(page.url).hostname != LOGIN_HOST:
        return {"fields": [], "buttons": [], "calls": [], "messages": ["Ожидаем ответ X5ID…"]}
    return page.evaluate(PROJECT)


def interact_login(page, action):
    if urlsplit(page.url).hostname != LOGIN_HOST:
        return 409
    requested = action.get("button")
    values = action.get("values")
    if not isinstance(values, dict) or len(values) > 3 or not all(
        kind in ("phone", "code", "password") and isinstance(value, str) and len(value) <= 64
        for kind, value in values.items()
    ):
        return 400
    controls = describe_login(page)
    buttons = controls["buttons"]
    button = next((item for item in buttons if item["id"] == requested), None)
    if requested is not None and (not button or button["label"] != action.get("label")):
        return 409
    for kind, value in values.items():
        if not value:
            continue
        fields = [field for field in controls["fields"] if field["kind"] == kind]
        if not fields:
            return 409
        first = page.locator(f'[data-x5-mobile-id="{fields[0]["id"]}"]')
        if kind == "code" and len(fields) > 1 and all(field["max"] == 1 for field in fields):
            if not re.fullmatch(r"[0-9]+", value) or len(value) != len(fields):
                return 422
            for field, digit in zip(fields, value):
                page.locator(f'[data-x5-mobile-id="{field["id"]}"]').fill(digit)
        else:
            first.fill(value)
    # Some OTP forms submit as soon as the last digit is entered.
    if button and urlsplit(page.url).hostname == LOGIN_HOST:
        target = page.locator(f'[data-x5-mobile-id="{button["id"]}"]')
        if target.is_visible() and target.is_enabled():
            target.click()
        elif "code" not in values:
            return 422
    elif requested is None and "code" not in values:
        return 409
    return 204
