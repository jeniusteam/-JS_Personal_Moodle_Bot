import asyncio
import logging
import os
import re
import html
import shutil
import tempfile
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, URLInputFile, FSInputFile, InputMediaDocument, ReplyKeyboardMarkup, KeyboardButton
from playwright.async_api import async_playwright

# Токен берётся только из переменной окружения BOT_TOKEN (задаётся в панели хостинга).
# В коде и в репозитории токена нет.
TOKEN = (os.getenv("BOT_TOKEN") or "").strip().strip('"').strip("'")
if not TOKEN:
    raise SystemExit(
        "Не найден токен бота. Задайте переменную окружения BOT_TOKEN "
        "(токен из @BotFather вида 123456789:AAE...) в настройках хостинга."
    )

dp = Dispatcher()

class LoginState(StatesGroup):
    waiting_for_credentials = State()

class UploadingState(StatesGroup):
    waiting_for_files = State()


class MoodleError(Exception):
    """Ошибка работы с Moodle. key — ключ локализованного текста в TEXTS."""
    def __init__(self, key):
        super().__init__(key)
        self.key = key


MAX_INLINE_BUTTONS = 100   # Telegram разрешает максимум 100 кнопок в одной inline-клавиатуре

# Moodle показывает «Мої курси» постранично (по 12 штук). Раньше бот читал только первую страницу,
# поэтому курсы со второй (укр. мова, фізика и т.д.) в боте не появлялись и были обрезаны до 15.
# Теперь список берётся так же, как на сайте: внутренним AJAX-методом Moodle с limit=0 («без ограничения»).
COURSES_AJAX_JS = """async () => {
    const sesskey = (window.M && M.cfg && M.cfg.sesskey) || "";
    if (!sesskey) return null;
    const method = "core_course_get_enrolled_courses_by_timeline_classification";
    const r = await fetch("/lib/ajax/service.php?sesskey=" + encodeURIComponent(sesskey) + "&info=" + method, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify([{
            index: 0, methodname: method,
            args: { offset: 0, limit: 0, classification: "all", sort: "fullname",
                    customfieldname: "", customfieldvalue: "" }
        }])
    });
    if (!r.ok) return null;
    const j = await r.json();
    if (!Array.isArray(j) || !j[0] || j[0].error) return null;
    const courses = (j[0].data && j[0].data.courses) || [];
    return courses.map(c => ({ name: c.fullname || "", url: c.viewurl || "" }));
}"""

# Быстрая параллельная проверка статуса всех заданий курса: вместо открытия отдельной страницы
# на каждое задание (по очереди, с паузой 1.5 сек) страницы запрашиваются через fetch по 6 штук одновременно.
ASSIGN_STATUS_JS = """async (urls) => {
    const results = new Array(urls.length).fill(false);
    let next = 0;
    async function worker() {
        while (true) {
            const idx = next++;
            if (idx >= urls.length) return;
            try {
                const r = await fetch(urls[idx], { credentials: "same-origin" });
                const text = await r.text();
                const doc = new DOMParser().parseFromString(text, "text/html");
                doc.querySelectorAll("script, style").forEach(e => e.remove());
                const links = doc.querySelectorAll('a[href*="assignsubmission_file"]');
                const bodyText = doc.body ? doc.body.textContent : "";
                results[idx] = links.length > 0 || bodyText.includes('Здано на оцінення') || bodyText.includes('Відповідь надіслано') || bodyText.includes('Оцінено');
            } catch (e) {
                results[idx] = false;
            }
        }
    }
    await Promise.all(Array.from({ length: 6 }, worker));
    return results;
}"""

# Разбор страницы задания. Все «запасные» тексты (нет описания, название по умолчанию и т.д.)
# передаются из Python (L), чтобы они были на выбранном языке бота.
TASK_DATA_JS = """(L) => {
    let main = document.querySelector('#region-main') || document.body;

    let titleEl = main.querySelector('h1') || main.querySelector('.page-header h2') || main.querySelector('h2');
    let assignTitle = titleEl ? titleEl.innerText.trim() : L.defTitle;

    let introEl = main.querySelector('#intro') || main.querySelector('.activity-description') || main.querySelector('.generalbox');
    let description = L.noDesc;
    if (introEl) {
        let clone = introEl.cloneNode(true);
        let unwanted = clone.querySelectorAll('.attachments, .fileuploadiso, a[href*="introattachment"], a[href*="pluginfile.php"], img, small, .date');
        unwanted.forEach(el => el.remove());
        let textOnly = clone.innerText.trim();
        let lines = textOnly.split('\\n').map(l => l.trim()).filter(l => {
            let low = l.toLowerCase();
            let isDate = low.includes('жовтня') || low.includes('листопада') || low.includes('вересня') ||
                         low.includes('січня') || low.includes('лютого') || low.includes('березня') ||
                         low.includes('квітня') || low.includes('травня') || low.includes('червня') ||
                         low.includes('липня') || low.includes('серпня') || low.includes('грудня');
            return l.length > 2 && !isDate;
        });
        if (lines.length > 0) description = lines.join('\\n');
    }

    let status_text = "";
    let rows = main.querySelectorAll('table tr');
    rows.forEach(r => {
        let th = r.querySelector('th');
        let td = r.querySelector('td');
        if (th && td) {
            let header = th.innerText.trim();
            let val = td.innerText.trim();
            if (header.includes('Статус роботи') || header.includes('Статус оцінення') || header.includes('Оцінка')) {
                status_text += "▪️ " + header + ": " + val + "\\n";
            }
        }
    });
    if (!status_text) status_text = L.defStatus;

    let teacher_files = [];
    let tLinks = main.querySelectorAll('a[href*="introattachment"], a[href*="pluginfile.php"]');
    tLinks.forEach(link => {
        let href = link.href;
        if (!href.includes('assignsubmission_file')) {
            let url = href;
            if (!url.includes('forcedownload=1')) {
                url += (url.includes('?') ? '&' : '?') + 'forcedownload=1';
            }
            teacher_files.push({ name: link.innerText.trim() || L.defTeacherFile, url: url });
        }
    });

    let uniqueTeacherFiles = [];
    let seenT = new Set();
    teacher_files.forEach(f => {
        if (!seenT.has(f.url) && f.name.length > 2) {
            seenT.add(f.url);
            uniqueTeacherFiles.push(f);
        }
    });

    let student_files = [];
    let fileLinks = main.querySelectorAll('a[href*="assignsubmission_file"]');
    fileLinks.forEach(link => {
        let url = link.href;
        if (!url.includes('forcedownload=1')) {
            url += (url.includes('?') ? '&' : '?') + 'forcedownload=1';
        }
        student_files.push({ name: link.innerText.trim() || L.defStudentFile, url: url });
    });

    let uniqueStudentFiles = [];
    let seenS = new Set();
    student_files.forEach(f => {
        if (!seenS.has(f.url)) {
            seenS.add(f.url);
            uniqueStudentFiles.push(f);
        }
    });

    return {
        assign_title: assignTitle,
        description: description,
        status_info: status_text,
        teacher_files: uniqueTeacherFiles,
        student_files: uniqueStudentFiles
    };
}"""


async def block_heavy_resources(context):
    """Не грузим картинки, шрифты и медиа: боту они не нужны, а страницы открываются заметно быстрее."""
    async def handler(route):
        if route.request.resource_type in ("image", "font", "media"):
            await route.abort()
        else:
            await route.continue_()
    await context.route("**/*", handler)


async def moodle_login_fast(page, username, password):
    """Вход в Moodle без фиксированных пауз (click сам дожидается перехода после отправки формы)."""
    await page.goto("https://moodle.zieit.zp.ua/login/index.php", wait_until="domcontentloaded")
    await page.fill("#username", username)
    await page.fill("#password", password)
    await page.click("#loginbtn")
    await page.wait_for_load_state("domcontentloaded")


async def collect_courses_dom(page):
    """Запасной вариант: читаем карточки со страницы. Сначала пытаемся переключить «Показати 12» → «Усі»."""
    try:
        await page.click("[data-action='limit-toggle']", timeout=3000)
        await page.click("[data-limit='0']", timeout=3000)
        await page.wait_for_timeout(2500)
    except Exception:
        pass
    out = []
    for el in await page.locator("a[href*='/course/view.php?id=']").all():
        out.append({"name": (await el.inner_text()).strip(), "url": await el.get_attribute("href")})
    return out


async def collect_courses_all(page):
    """Все курсы пользователя (а не только первые 12). Возвращает {название: id курса} без дублей."""
    raw = None
    try:
        raw = await page.evaluate(COURSES_AJAX_JS)
    except Exception:
        raw = None
    if not isinstance(raw, list) or not raw:
        raw = await collect_courses_dom(page)

    courses = {}
    seen_ids = set()
    for item in raw:
        name = html.unescape(str((item or {}).get("name") or "")).strip()
        url = (item or {}).get("url") or ""
        if len(name) <= 3 or not url:
            continue
        low = name.lower()
        if "назва курсу" in low or "оголошення" in low:
            continue
        m = re.search(r"/course/view\.php\?(?:[^#]*&)?id=(\d+)", url)
        if not m:
            continue
        course_id = m.group(1)
        if course_id in seen_ids:
            continue
        seen_ids.add(course_id)
        key = name if name not in courses else f"{name} ({course_id})"   # одинаковые названия не затирают друг друга
        courses[key] = course_id
    return courses


def build_courses_keyboard(courses):
    rows = []
    for name, course_id in list(courses.items())[:MAX_INLINE_BUTTONS]:
        short_name = name if len(name) < 35 else name[:32] + "..."
        rows.append([InlineKeyboardButton(text=short_name, callback_data=f"course_{course_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Надежная асинхронная анимация с переключением точек и абзацем
async def run_animation(message_msg, base_text):
    dots = [".", "..", "..."]
    idx = 0
    try:
        while True:
            # Меняем текст так, чтобы каждый кадр реально отличался от предыдущего
            text = f"{base_text}{dots[idx % len(dots)]}"
            await message_msg.edit_text(text, parse_mode="HTML")
            idx += 1
            await asyncio.sleep(0.8)
    except asyncio.CancelledError:
        pass
    except Exception:
        pass

TEXTS = {
    "uk": {
        "btn_login": "◈ Увійти в акаунт",
        "btn_logout": "⇥ Вийти з акаунта",
        "btn_safety": "🛡 А мої дані в безпеці?",
        "btn_how": "≡ Як користуватися ботом?",
        "btn_team": "✳️ Команда JeniusTeam",
        "btn_schedule": "📅 Розклад",
        "btn_lang": "🌐 Змінити мову",
        
        "welcome": (
            "Ласкаво просимо до бота Moodle ЗІЕІТ! 👋\n"
            "Для входу в особистий кабінет скористайтеся кнопкою <b>«🗔 Open»</b>\n"
            "───────АБО───────\n"
            "ведіть логін і пароль від Moodle через пробіл:\n"
            "<b>логін пароль</b>\n"
            "<i>Наприклад: username password</i>\n\n"
            "◈ Авторизація безпечна і проходить напряму через Moodle."
        ),
        "already_logged": "🎉 <b>Успішний вхід!</b>\n\n▸ Виберіть курс, у якому хочете перевірити завдання:",
        "format_error": (
            "<b>Не вдалося увійти в Moodle</b> ⚠️\n"
            "Перевірте, чи правильні <b>логін і пароль</b>, і надішліть їх одним повідомленням через пробіл.\n"
            "<i>Приклад:</i>\n"
            "<b>username password</b>"
        ),
        "login_error": "❌ <b>Не вийшло увійти в Moodle.</b>\nПеревірте дані та спробуйте ще раз через кнопку «◈ Увійти в акаунт».",
        "success_login": "✅ <b>Успішний вхід!</b>\n\n▸ Виберіть курс, у якому хочете перевірити завдання:",
        
        "logout_success": "⇥ <b>Ви успішно вийшли з акаунта.</b>",
        "already_logged_out": "ⓘ Ви вже вийшли з акаунта.",
        
        "safety_info": (
            "<b>🛡 А мої дані в безпеці?</b>\n\n"
            "<b>Так, вони в безпеці. Ось як бот працює з вашими даними:</b>\n\n"
            "<b>Миттєве видалення пароля:</b> Після отримання логіна і пароля бот <b>видаляє повідомлення з ними з чату</b>. Це знижує ймовірність того, що ваші дані побачать сторонні, <i>наприклад, при відкритому чаті на вашому пристрої</i>.\n"
            "───────────────\n"
            "<b>Жодних паролів у базі:</b> Бот <b>не записує ваші логіни і паролі в базу даних чи файли</b>. На час сесії вони зберігаються лише в оперативній пам'яті бота і видаляються після виходу з акаунта або перезапуску бота.\n"
            "───────────────\n"
            "<b>Авторизація через Moodle:</b> Бот використовує введені дані для входу на <b>офіційний сайт Moodle ЗІЕІТ</b>. <i>Вони потрібні тільки для авторизації.</i>\n"
            "───────────────\n"
            "<b>Вихід з акаунта:</b> При натисканні кнопки <b>«⇥ Вийти з акаунта»</b> бот завершує поточну сесію. <i>Для повторного входа знадобиться знову авторизуватися.</i>\n\n"
            "©️ JeniusTeam"
        ),
        "how_info": (
            "📖 <b>ІНСТРУКЦІЯ З ВИКОРИСТАННЯ БОТА</b>\n\n"
            "<b>1. ◈ Як переглянути і здати завдання?</b>\n\n"
            "<b>Крок 1. 🔐 Авторизація</b>\n"
            "<blockquote>▸ Для початку роботи надішліть команду <b>/start</b> або натисніть кнопку <b>«◈ Увійти в акаунт»</b> в меню бота.\n"
            "▸ Для входу в акаунт введіть <b>логін і пароль від Moodle</b> в наступному форматі (<i>суворо через пробіл</i>):\n"
            "<b>username password</b>\n"
            "<i>Наприклад: username password</i></blockquote>\n"
            "<b>Крок 2. 📚 Вибір курсу і завдання</b>\n"
            "<blockquote>▸ Після успішної авторизації бот відобразить список доступних курсів.\n"
            "▸ Виберіть потрібний курс, щоб відкрити <b>список доступних завдань</b>.\n"
            "<b>Статуси завдань позначаються наступними символами:</b>\n"
            "❌ — завдання ще не здано;\n"
            "✅ — завдання успішно здано.</blockquote>\n"
            "<b>Крок 3. 📤 Відправка роботи</b>\n"
            "<blockquote>▸ Виберіть завдання, яке хочете виконати.\n"
            "▸ Бот надішле вам його опис, інформацію про статус і всі файли, прикріплені викладачем.\n"
            "▸ В меню завдання виберіть дію <b>«📤 Прикріпити файли»</b>.\n"
            "▸ Надішліть боту <b>один або кілька файлів</b> з виконаною роботою: <i>документи, фотографії, архіви та інші матеріали.</i>\n"
            "▸ Коли закінчите, натисніть кнопку <b>«✅ Надіслати роботу»</b>.\n"
            "▸ Після успішної відправки матеріалів у Moodle бот сповістить вас повідомленням <b>«🎉 Робота успішно надіслана в Moodle!»</b>.</blockquote>\n"
            "<b>Крок 4. ⇥ Вихід з акаунта</b>\n"
            "<blockquote>▸ Щоб <i>завершити сеанс</i> і вийти з облікового запису, надішліть команду <b>/exit</b> або натисніть кнопку <b>«⇥ Вийти з акаунта»</b> в меню бота.</blockquote>\n"
            "───────────────\n"
            "<b>2. 🗑 Як видалити здане завдання?</b>\n"
            "<blockquote>Щоб видалити раніше відправлену роботу, виконайте наступні дії:\n"
            "1. ▸ Перейдіть до потрібного курсу і виберіть завдання, яке хочете видалити. Для цього скористайтеся кнопкою <b>«⬅️ Назад до курсів»</b> або <b>«⬅️ Назад до завдань»</b>, якщо ви вже перебуваєте у відповідному розділі.\n"
            "2. ▸ Відкрийте вибране завдання.\n"
            "3. ▸ В меню завдання виберіть кнопку <b>«🗑 Видалити роботу»</b>.\n"
            "4. ▸ Підтвердіть видалення, натиснувши кнопку <b>«✅ Так, видалити»</b>.\n"
            "✅ Після успішного виконання операції бот повідомить, що <b>робота видалена</b>.</blockquote>\n"
            "───────────────\n"
            "<b>3. 📅 Як подивитися розклад?</b>\n"
            "<blockquote>▸ Для отримання розкладу натисніть кнопку <b>«📅 Розклад»</b> в меню бота або надішліть команду <b>/schedule</b>.\n"
            "▸ Далі бот запропонує вибрати курс, для якого необхідно подивитися розклад (<i>з 1-го по 4-й курс</i>).\n"
            "▸ Виберіть відповідний варіант, і бот надішле вам відповідний розклад.\n"
            "📌 <b>Зверніть увагу:</b> для перегляду розкладу авторизація в акаунті не потрібна.</blockquote>\n"
            "───────────────\n"
            "<b>4. 🌐 Як змінити мову інтерфейсу?</b>\n"
            "<blockquote>▸ Щоб змінити мову бота, надішліть команду <b>/language</b> або натисніть кнопку <b>«🌐 Змінити мову»</b> в меню бота.\n"
            "▸ Бот запропонує список доступних мов.\n"
            "▸ Виберіть відповідний варіант, після чого мова інтерфейсу автоматично зміниться.\n"
            "✅ Після успішної зміни мови бот надішле відповідне повідомлення.</blockquote>\n\n"
            "©️ JeniusTeam"
        ),
        "team_info": (
            "✳️ <b>JeniusTeam</b>\n\n"
            "<b>JeniusTeam</b> — анонімна команда IT-розробників. Наші напрямки:\n"
            "<blockquote>▸ 🌐 Розробка веб-сайтів.\n"
            "▸ 🤖 Створення та підтримка Telegram-ботів.\n"
            "▸ ⚙️ Розробка програмного забезпечення.\n"
            "▸ 💡 Робота над власними IT-проєктами.</blockquote>\n\n"
            "📢 <b>Наш Telegram-канал:</b> <a href=\"https://t.me/jenius_team\">тиць</a>"
        ),
        
        "schedule_prompt": "📅 <b>Виберіть курс, для якого хочете подивитися розклад:</b>",
        "schedule_btn_1": "1 курс (К9)",
        "schedule_btn_2": "2 курс",
        "schedule_btn_3": "3 курс",
        "schedule_btn_4": "4 курс",
        "back_to_courses": "⬅️ Назад до курсів",
        
        "lang_prompt": "🌐 <b>Виберіть мову інтерфейсу:</b>",
        "lang_changed": "✅ <b>Мову успішно змінено на українську</b>.",
        
        "anim_login": "Вхід у систему",
        "anim_search": "Шукаю завдання в цьому курсі",
        "anim_load_task": "Завантажую інформацію про завдання",
        "anim_upload": "Відправляю вашу роботу в Moodle",
        "anim_delete": "Видаляю роботу з Moodle",
        
        "no_courses": "⚠️ <b>Не вдалося знайти доступні курси.</b>",
        "no_tasks": "∅ Схоже, тут поки <b>немає доступних завдань.</b>",
        "tasks_header": "▤ <b>Курс:</b> {course_name}\n\n▸ <b>Доступні завдання:</b>",
        "default_status": "▪️ Статус роботи: Не здано\n▪️ Статус оцінення: Не оцінено",
        "no_description": "Опис відсутній.",
        "default_title": "Завдання",
        "default_course": "Курс Moodle",
        "default_teacher_file": "Файл завдання",
        "default_student_file": "Моя робота",
        "task_card": "▤ <b>Курс: {course_name}\n ▸ Завдання:</b> {assign_title}\n ≡ <b>Інформація про завдання:</b>\n<i>{description}</i>\n\n◉ <b>Статус і оцінка:</b>\n{status_info}",
        "teacher_file_single": "↳ <b>Матеріал від викладача:</b>",
        "teacher_file_multi": "↳ Матеріали від викладача:",
        "student_file_single": "⇧ <b>Ваш відправлений файл:</b>",
        "student_file_multi": "⇧ Ваші відправлені файли:",
        "actions_prompt": "<b>Що Ви хочете зробити?</b>",
        "btn_attach_files": "📤 Прикріпити файли",
        "btn_delete_work": "🗑 Видалити роботу",
        "btn_back_tasks": "⬅️ Назад до завдань",
        "btn_back_task": "⬅️ Назад до завдання",
        "btn_send_work": "✅ Надіслати роботу",
        "btn_cancel": "❌ Скасувати",
        "btn_yes_delete": "✅ Так, видалити",
        "btn_delete_file": "❌ Видалити: {name}",
        "upload_prompt": "📤 <b>Відправка файлів:</b> Файли ще не додані.\n\nНадішліть сюди один або кілька файлів: документи, фотографії, архіви та інші матеріали.\n\n<i>Коли закінчите, натисніть кнопку відправки</i> 👇",
        "upload_added": "📤 <b>Відправка файлів:</b> Додано файлів: <b>{count}</b>\n\n{files}\n\nНатисніть кнопку нижче, щоб видалити непотрібний файл, або надішліть наступний:",
        "no_files_yet": "Файли ще не додані.",
        "file_deleted": "🗑 Файл {filename} видалено зі списку.",
        "no_files": "⚠️ Ви не прикріпили жодного файлу!",
        "upload_success": "🎉 <b>Робота успішно надіслана в Moodle!</b>",
        "upload_error": "❌ <b>Не вийшло відправити файли.</b>",
        "del_confirm": "⚠️ <b>Ви впевнені, що хочете видалити свою роботу?</b>",
        "del_error_moodle": "❌ <b>Не вдалося підтвердити видалення роботи в Moodle.</b>",
        "del_error": "⚠️ <b>Не вийшло видалити роботу.</b>",
        "err_submit_login": "Не вдалося увійти в Moodle",
        "err_form_closed": "Форма завантаження недоступна (термін здачі вийшов або здачу закрито)",
        "err_no_files_shown": "Після збереження Moodle не показав завантажені файли",
        "err_login": "⚠️ Помилка входу: {e}",
        "err_course": "❌ <b>Не вдалося відкрити курс.</b>",
        "err_generic": "⚠️ Помилка: {e}"
    },
    "ru": {
        "btn_login": "◈ Войти в аккаунт",
        "btn_logout": "⇥ Выйти из аккаунта",
        "btn_safety": "🛡 А мои данные в безопасности?",
        "btn_how": "≡ Как пользоваться ботом?",
        "btn_team": "✳️ Команда JeniusTeam",
        "btn_schedule": "📅 Расписание",
        "btn_lang": "🌐 Поменять язык",
        
        "welcome": (
            "Добро пожаловать в бот Moodle ЗИЭИТ! 👋\n"
            "Для входа в личный кабинет воспользуйтесь кнопкой <b>«🗔 Open»</b>\n"
            "───────ИЛИ───────\n"
            "введите логин и пароль от Moodle через пробел:\n"
            "<b>логин пароль</b>\n"
            "<i>Например: username password</i>\n\n"
            "◈ Авторизация безопасна и проходит напрямую через Moodle."
        ),
        "already_logged": "🎉 <b>Успешный вход!</b>\n\n▸ Выберите курс, в котором хотите проверить задания:",
        "format_error": (
            "<b>Не удалось войти в Moodle</b> ⚠️\n"
            "Проверьте, правильны ли <b>логин и пароль</b>, и отправьте их одним сообщением через пробел.\n"
            "<i>Пример:</i>\n"
            "<b>username password</b>"
        ),
        "login_error": "❌ <b>Не получилось войти в Moodle.</b>\nПроверьте данные и попробуйте ещё раз через кнопку «◈ Войти в аккаунт».",
        "success_login": "✅ <b>Успешный вход!</b>\n\n▸ Выберите курс, в котором хотите проверить задания:",
        
        "logout_success": "⇥ <b>Вы успешно вышли из аккаунта.</b>",
        "already_logged_out": "ⓘ Вы уже вышли из аккаунта.",
        
        "safety_info": (
            "<b>🛡 А мои данные в безопасности?</b>\n\n"
            "<b>Да, они в безопасности. Вот как бот работает с вашими данными:</b>\n\n"
            "<b>Мгновенное удаление пароля:</b> После получения логина и пароля бот <b>удаляет сообщение с ними из чата</b>. Это снижает вероятность того, что ваши данные увидят посторонние, <i>например, при открытом чате на вашем устройстве</i>.\n"
            "───────────────\n"
            "<b>Никаких паролей в базе:</b> Бот <b>не записывает ваши логины и пароли в базу данных или файлы</b>. На время сессии они хранятся только в оперативной памяти бота и удаляются после выхода из аккаунта или перезапуска бота.\n"
            "───────────────\n"
            "<b>Авторизация через Moodle:</b> Бот использует введённые данные для входа на <b>официальный сайт Moodle ЗИЭИТ</b>. <i>Они нужны только для авторизации.</i>\n"
            "───────────────\n"
            "<b>Выход из аккаунта:</b> При нажатии кнопки <b>«⇥ Выйти из аккаунта»</b> бот завершает текущую сессию. <i>Для повторного входа потребуется снова авторизоваться.</i>\n\n"
            "©️ JeniusTeam"
        ),
        "how_info": (
            "📖 <b>ИНСТРУКЦИЯ ПО ИСПОЛЬЗОВАНИЮ БОТА</b>\n\n"
            "<b>1. ◈ Как просмотреть и сдать задание?</b>\n\n"
            "<b>Шаг 1. 🔐 Авторизация</b>\n"
            "<blockquote>▸ Для начала работы отправьте команду <b>/start</b> или нажмите кнопку <b>«◈ Войти в аккаунт»</b> в меню бота.\n"
            "▸ Для входа в аккаунт введите <b>логин и пароль от Moodle</b> в следующем формате (<i>строго через пробел</i>):\n"
            "<b>username password</b>\n"
            "<i>Например: username password</i></blockquote>\n"
            "<b>Шаг 2. 📚 Выбор курса и задания</b>\n"
            "<blockquote>▸ После успешной авторизации бот отобразит список доступных курсов.\n"
            "▸ Выберите нужный курс, чтобы открыть <b>список доступных заданий</b>.\n"
            "<b>Статусы заданий обозначаются следующими символами:</b>\n"
            "❌ — задание ещё не сдано;\n"
            "✅ — задание успешно сдано.</blockquote>\n"
            "<b>Шаг 3. 📤 Отправка работы</b>\n"
            "<blockquote>▸ Выберите задание, которое хотите выполнить.\n"
            "▸ Бот отправит вам его описание, информацию о статусе и все файлы, прикреплённые преподавателем.\n"
            "▸ В меню задания выберите действие <b>«📤 Прикрепить файлы»</b>.\n"
            "▸ Отправьте боту <b>один или несколько файлов</b> с выполненной работой: <i>документы, фотографии, архивы и другие материалы.</i>\n"
            "▸ Когда закончите, нажмите кнопку <b>«✅ Отправить работу»</b>.\n"
            "▸ После успешной отправки материалов в Moodle бот уведомит вас сообщением <b>«🎉 Работа успешно отправлена в Moodle!»</b>.</blockquote>\n"
            "<b>Шаг 4. 🚪 Выход из аккаунта</b>\n"
            "<blockquote>▸ Чтобы <i>завершить сеанс</i> и выйти из учётной записи, отправьте команду <b>/exit</b> или нажмите кнопку <b>«⇥ Выйти из аккаунта»</b> в меню бота.</blockquote>\n"
            "───────────────\n"
            "<b>2. 🗑 Как удалить сданное задание?</b>\n"
            "<blockquote>Чтобы удалить ранее отправленную работу, выполните следующие действия:\n"
            "1. ▸ Перейдите к нужному курсу и выберите задание, которое хотите удалить. Для этого воспользуйтесь кнопкой <b>«⬅️ Назад к курсам»</b> или <b>«⬅️ Назад к заданиям»</b>, если вы уже находитесь в соответствующем разделе.\n"
            "2. ▸ Откройте выбранное задание.\n"
            "3. ▸ В меню задания выберите кнопку <b>«🗑 Удалить работу»</b>.\n"
            "4. ▸ Подтвердите удаление, нажав кнопку <b>«✅ Да, удалить»</b>.\n"
            "✅ После успешного выполнения операции бот сообщит, что <b>работа удалена</b>.</blockquote>\n"
            "───────────────\n"
            "<b>3. 📅 Как посмотреть расписание?</b>\n"
            "<blockquote>▸ Для получения расписания нажмите кнопку <b>«📅 Расписание»</b> в меню бота или отправьте команду <b>/schedule</b>.\n"
            "▸ Далее бот предложит выбрать курс, для которого необходимо посмотреть расписание (<i>с 1-го по 4-й курс</i>).\n"
            "▸ Выберите подходящий вариант, и бот отправит вам соответствующее расписание.\n"
            "📌 <b>Обратите внимание:</b> для просмотра расписания авторизация в аккаунте не требуется.</blockquote>\n"
            "───────────────\n"
            "<b>4. 🌐 Как изменить язык интерфейса?</b>\n"
            "<blockquote>▸ Чтобы сменить язык бота, отправьте команду <b>/language</b> или нажмите кнопку <b>«🌐 Поменять язык»</b> в меню бота.\n"
            "▸ Бот предложит список доступных языков.\n"
            "▸ Выберите подходящий вариант, после чего язык интерфейса автоматически изменится.\n"
            "✅ После успешного изменения языка бот отправит соответствующее уведомление.</blockquote>\n\n"
            "©️ JeniusTeam"
        ),
        "team_info": (
            "✳️ <b>JeniusTeam</b>\n\n"
            "<b>JeniusTeam</b> — анонимная команда IT-разработчиков. Наши направления:\n"
            "<blockquote>▸ 🌐 Разработка веб-сайтов.\n"
            "▸ 🤖 Создание и поддержка Telegram-ботов.\n"
            "▸ ⚙️ Разработка программного обеспечения.\n"
            "▸ 💡 Работа над собственными IT-проектами.</blockquote>\n\n"
            "📢 <b>Наш Telegram-канал:</b> <a href=\"https://t.me/jenius_team\">тык</a>"
        ),
        
        "schedule_prompt": "📅 <b>Выберите курс, для которого хотите посмотреть расписание:</b>",
        "schedule_btn_1": "1 курс (К9)",
        "schedule_btn_2": "2 курс",
        "schedule_btn_3": "3 курс",
        "schedule_btn_4": "4 курс",
        "back_to_courses": "⬅️ Назад к курсам",
        
        "lang_prompt": "🌐 <b>Выберите язык интерфейса:</b>",
        "lang_changed": "✅ <b>Язык успешно изменен на русский</b>.",
        
        "anim_login": "Вход в систему",
        "anim_search": "Ищу задания в этом курсе",
        "anim_load_task": "Загружаю информацию о задании",
        "anim_upload": "Отправляю Вашу работу в Moodle",
        "anim_delete": "Удаляю работу из Moodle",
        
        "no_courses": "⚠️ <b>Не удалось найти доступные курсы.</b>",
        "no_tasks": "∅ Похоже, здесь пока <b>нет доступных заданий.</b>",
        "tasks_header": "▤ <b>Курс:</b> {course_name}\n\n▸ <b>Доступные задания:</b>",
        "default_status": "▪️ Статус работы: Не сдано\n▪️ Статус оценивания: Не оценено",
        "no_description": "Описание отсутствует.",
        "default_title": "Задание",
        "default_course": "Курс Moodle",
        "default_teacher_file": "Файл задания",
        "default_student_file": "Моя работа",
        "task_card": "▤ <b>Курс: {course_name}\n▸ Задание:</b> {assign_title}\n≡ <b>Информация о задании:</b>\n<i>{description}</i>\n\n◉ <b>Статус и оценка:</b>\n{status_info}",
        "teacher_file_single": "↳ <b>Материал от преподавателя:</b>",
        "teacher_file_multi": "↳ Материалы от преподавателя:",
        "student_file_single": "⇧ <b>Ваш отправленный файл:</b>",
        "student_file_multi": "⇧ Ваши отправленные файлы:",
        "actions_prompt": "<b>Что Вы хотите сделать?</b>",
        "btn_attach_files": "📤 Прикрепить файлы",
        "btn_delete_work": "🗑 Удалить работу",
        "btn_back_tasks": "⬅️ Назад к заданиям",
        "btn_back_task": "⬅️ Назад к заданию",
        "btn_send_work": "✅ Отправить работу",
        "btn_cancel": "❌ Отменить",
        "btn_yes_delete": "✅ Да, удалить",
        "btn_delete_file": "❌ Удалить: {name}",
        "upload_prompt": "📤 <b>Отправка файлов:</b> Файлы еще не добавлены.\n\nОтправьте сюда один или несколько файлов: документы, фотографии, архивы и другие материалы.\n\n<i>Когда закончите, нажмите кнопку отправки</i> 👇",
        "upload_added": "📤 <b>Отправка файлов:</b> Добавлено файлов: <b>{count}</b>\n\n{files}\n\nНажмите на кнопку ниже, чтобы удалить ненужный файл, или отправьте следующий:",
        "no_files_yet": "Файлы еще не добавлены.",
        "file_deleted": "🗑 Файл {filename} удалён из списка.",
        "no_files": "⚠️ Вы не прикрепили ни одного файла!",
        "upload_success": "🎉 <b>Работа успешно отправлена в Moodle!</b>",
        "upload_error": "❌ <b>Не получилось отправить файлы.</b>",
        "del_confirm": "⚠️ <b>Вы уверены, что хотите удалить свою работу?</b>",
        "del_error_moodle": "❌ <b>Не удалось подтвердить удаление работы в Moodle.</b>",
        "del_error": "⚠️ <b>Не получилось удалить работу.</b>",
        "err_submit_login": "Не удалось войти в Moodle",
        "err_form_closed": "Форма загрузки недоступна (срок сдачи вышел или сдача закрыта)",
        "err_no_files_shown": "После сохранения Moodle не показал загруженные файлы",
        "err_login": "⚠️ Ошибка входа: {e}",
        "err_course": "❌ <b>Не удалось открыть курс.</b>",
        "err_generic": "⚠️ Ошибка: {e}"
    }
}

def get_kb(lang="uk"):
    t = TEXTS.get(lang, TEXTS["uk"])
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t["btn_login"]), KeyboardButton(text=t["btn_logout"]), KeyboardButton(text=t["btn_safety"])],
            [KeyboardButton(text=t["btn_schedule"]), KeyboardButton(text=t["btn_lang"])],
            [KeyboardButton(text=t["btn_how"]), KeyboardButton(text=t["btn_team"])]
        ],
        resize_keyboard=True,
        is_persistent=True
    )

def get_user_lang(state_data):
    return state_data.get("lang", "uk")


def back_to_task_kb(t, assign_id):
    """Одна кнопка «Назад до завдання»."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["btn_back_task"], callback_data=f"assign_{assign_id}")]
    ])


async def safe_delete_messages(bot, chat_id, msg_ids):
    for m_id in msg_ids or []:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=m_id)
        except Exception:
            pass


@dp.message(F.text.in_(["⇥ Выйти из аккаунта", "⇥ Вийти з акаунта"]))
@dp.message(Command("exit"))
async def cmd_exit(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    username = data.get("username")
    
    if not username:
        await message.answer(t["already_logged_out"], reply_markup=get_kb(lang), parse_mode="HTML")
        return

    old_exit_id = data.get("exit_msg_id")
    if old_exit_id:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=old_exit_id)
        except:
            pass

    msg_ids = data.get("task_msg_ids", [])
    for m_id in msg_ids:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=m_id)
        except:
            pass

    courses_msg_id = data.get("courses_msg_id")
    if courses_msg_id:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=courses_msg_id)
        except:
            pass

    await state.clear()
    await state.update_data(lang=lang)
    
    msg = await message.answer(t["logout_success"], reply_markup=get_kb(lang), parse_mode="HTML")
    await state.update_data(exit_msg_id=msg.message_id)

@dp.message(F.text.in_(["📅 Расписание", "📅 Розклад"]))
@dp.message(Command("schedule"))
async def cmd_schedule(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["schedule_btn_1"], callback_data="sched_1")],
        [InlineKeyboardButton(text=t["schedule_btn_2"], callback_data="sched_2")],
        [InlineKeyboardButton(text=t["schedule_btn_3"], callback_data="sched_3")],
        [InlineKeyboardButton(text=t["schedule_btn_4"], callback_data="sched_4")]
    ])
    await message.answer(t["schedule_prompt"], reply_markup=keyboard, parse_mode="HTML")

@dp.callback_query(F.data.startswith("sched_"))
async def process_schedule_selection(callback: CallbackQuery, state: FSMContext):
    course_num = callback.data.split("_")[1]
    urls = {
        "1": "https://www.zieit.edu.ua/wp-content/uploads/Rozklad/1k.xls",
        "2": "https://www.zieit.edu.ua/wp-content/uploads/Rozklad/2k.xls",
        "3": "https://www.zieit.edu.ua/wp-content/uploads/Rozklad/3k.xls",
        "4": "https://www.zieit.edu.ua/wp-content/uploads/Rozklad/4k.xls"
    }
    file_url = urls.get(course_num)
    if file_url:
        await callback.message.answer_document(URLInputFile(file_url, filename=f"Rozklad_{course_num}kurs.xls"))
    await callback.answer()

@dp.message(F.text.in_(["🌐 Поменять язык", "🌐 Змінити мову"]))
@dp.message(Command("language"))
async def cmd_language(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇺🇦 Українська", callback_data="lang_uk")],
        [InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru")]
    ])
    await message.answer(t["lang_prompt"], reply_markup=keyboard, parse_mode="HTML")

@dp.callback_query(F.data.startswith("lang_"))
async def process_language_selection(callback: CallbackQuery, state: FSMContext):
    new_lang = callback.data.split("_")[1]
    await state.update_data(lang=new_lang)
    t = TEXTS[new_lang]
    
    try:
        await callback.message.delete()
    except:
        pass
        
    await callback.message.answer(t["lang_changed"], reply_markup=get_kb(new_lang), parse_mode="HTML")
    await callback.answer()

@dp.message(CommandStart())
async def cmd_start_command(message: Message, state: FSMContext):
    await handle_login_trigger(message, state)

@dp.message(F.text.in_(["◈ Войти в аккаунт", "◈ Увійти в акаунт"]))
async def cmd_start_button(message: Message, state: FSMContext):
    await handle_login_trigger(message, state)

async def handle_login_trigger(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    courses = data.get("courses_cache", {})
    username = data.get("username")

    if username and courses:
        old_courses_id = data.get("courses_msg_id")
        if old_courses_id:
            try:
                await message.bot.delete_message(chat_id=message.chat.id, message_id=old_courses_id)
            except:
                pass

        keyboard = build_courses_keyboard(courses)
        
        msg = await message.answer(t["already_logged"], reply_markup=keyboard, parse_mode="HTML")
        await state.update_data(courses_msg_id=msg.message_id)
        return

    photo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Bot1.png")
    await message.answer_photo(
        photo=FSInputFile(photo_path),
        caption=t["welcome"],
        reply_markup=get_kb(lang),
        parse_mode="HTML"
    )
    await state.set_state(LoginState.waiting_for_credentials)

@dp.message(F.text.in_(["🛡 А мои данные в безопасности?", "🛡 А мої дані в безпеці?"]))
async def info_safety(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    await message.answer(TEXTS[lang]["safety_info"], reply_markup=get_kb(lang), parse_mode="HTML")

@dp.message(F.text.in_(["≡ Как пользоваться ботом?", "≡ Як користуватися ботом?"]))
async def info_how_to(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    await message.answer(TEXTS[lang]["how_info"], reply_markup=get_kb(lang), parse_mode="HTML")

@dp.message(F.text.in_(["✳️ Команда JeniusTeam"]))
async def info_team(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    await message.answer(TEXTS[lang]["team_info"], reply_markup=get_kb(lang), parse_mode="HTML", disable_web_page_preview=True)

@dp.message(LoginState.waiting_for_credentials)
async def process_credentials(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    
    menu_texts = [
        "◈ Войти в аккаунт", "◈ Увійти в акаунт",
        "⇥ Выйти из аккаунта", "⇥ Вийти з акаунта",
        "🛡 А мои данные в безопасности?", "🛡 А мої дані в безпеці?",
        "≡ Как пользоваться ботом?", "≡ Як користуватися ботом?",
        "✳️ Команда JeniusTeam",
        "📅 Расписание", "📅 Розклад",
        "🌐 Поменять язык", "🌐 Змінити мову"
    ]
    
    if message.text in menu_texts:
        await state.set_state(None)
        if message.text in ["🛡 А мои данные в безопасности?", "🛡 А мої дані в безпеці?"]:
            await info_safety(message, state)
        elif message.text in ["≡ Как пользоваться ботом?", "≡ Як користуватися ботом?"]:
            await info_how_to(message, state)
        elif message.text == "✳️ Команда JeniusTeam":
            await info_team(message, state)
        elif message.text in ["📅 Расписание", "📅 Розклад"]:
            await cmd_schedule(message, state)
        elif message.text in ["🌐 Поменять язык", "🌐 Змінити мову"]:
            await cmd_language(message, state)
        elif message.text in ["⇥ Выйти из аккаунта", "⇥ Вийти з акаунта"]:
            await cmd_exit(message, state)
        elif message.text in ["◈ Войти в аккаунт", "◈ Увійти в акаунт"]:
            await handle_login_trigger(message, state)
        return

    user_text = message.text.strip()

    try:
        await message.delete()
    except:
        pass

    parts = user_text.split(maxsplit=1)
    if len(parts) != 2:
        await message.answer(t["format_error"], reply_markup=get_kb(lang), parse_mode="HTML")
        return

    username, password = parts[0], parts[1]

    status_msg = await message.answer(f"{t['anim_login']}\n\n", parse_mode="HTML")
    anim_task = asyncio.create_task(run_animation(status_msg, t['anim_login']))

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()

        try:
            await page.goto("https://moodle.zieit.zp.ua/login/index.php")
            await page.fill("#username", username)
            await page.fill("#password", password)
            await page.click("#loginbtn")
            await page.wait_for_timeout(3000)

            current_url = page.url
            if "login" in current_url or await page.locator(".loginerrors").count() > 0:
                anim_task.cancel()
                try:
                    await status_msg.delete()
                except:
                    pass
                
                await message.answer(t["login_error"], reply_markup=get_kb(lang), parse_mode="HTML")
                await state.clear()
                await state.update_data(lang=lang)
                await browser.close()
                return

            await page.goto("https://moodle.zieit.zp.ua/my/courses.php")
            await page.wait_for_timeout(2500)

            courses = await collect_courses_all(page)

            anim_task.cancel()

            if not courses:
                try:
                    await status_msg.edit_text(TEXTS[lang]["no_courses"], parse_mode="HTML")
                except:
                    pass
                await browser.close()
                await state.clear()
                await state.update_data(lang=lang)
                return

            keyboard = build_courses_keyboard(courses)

            await state.set_state(None)
            await state.update_data(username=username, password=password, courses_cache=courses, lang=lang)

            try:
                await status_msg.delete()
            except:
                pass

            msg = await message.answer(t["success_login"], reply_markup=keyboard, parse_mode="HTML")
            await state.update_data(courses_msg_id=msg.message_id)

        except Exception as e:
            anim_task.cancel()
            try:
                await status_msg.edit_text(t["err_login"].format(e=e))
            except:
                pass
            await state.clear()
            await state.update_data(lang=lang)
        finally:
            await browser.close()

@dp.callback_query(F.data == "back_to_courses")
async def back_to_courses(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    courses = data.get("courses_cache", {})
    
    msg_ids = data.get("task_msg_ids", [])
    for m_id in msg_ids:
        try:
            await callback.bot.delete_message(chat_id=callback.message.chat.id, message_id=m_id)
        except:
            pass
    await state.update_data(task_msg_ids=[])

    try:
        await callback.message.delete()
    except:
        pass

    if not courses:
        await callback.message.answer(TEXTS[lang]["no_courses"], reply_markup=get_kb(lang), parse_mode="HTML")
        return

    keyboard = build_courses_keyboard(courses)
    msg = await callback.message.answer(t["success_login"], reply_markup=keyboard, parse_mode="HTML")
    await state.update_data(courses_msg_id=msg.message_id)

async def show_assignments_page(message_obj, state: FSMContext, course_id: str):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    username = data.get("username")
    password = data.get("password")
    courses_cache = data.get("courses_cache", {})
    
    msg_ids = data.get("task_msg_ids", [])
    for m_id in msg_ids:
        try:
            await message_obj.bot.delete_message(chat_id=message_obj.chat.id, message_id=m_id)
        except:
            pass
    await state.update_data(task_msg_ids=[])

    course_name = t["default_course"]
    for name, cid in courses_cache.items():
        if cid == course_id:
            course_name = name
            break

    await state.update_data(current_course_id=course_id, current_course_name=course_name)
    course_url = f"https://moodle.zieit.zp.ua/course/view.php?id={course_id}"

    try:
        await message_obj.delete()
    except:
        pass

    loading_msg = await message_obj.answer(f"{t['anim_search']}\n\n", parse_mode="HTML")
    anim_task = asyncio.create_task(run_animation(loading_msg, t['anim_search']))

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        await block_heavy_resources(context)
        page = await context.new_page()

        try:
            await moodle_login_fast(page, username, password)

            await page.goto(course_url, wait_until="domcontentloaded")
            try:
                await page.wait_for_selector("a[href*='/mod/assign/view.php']", state="attached", timeout=5000)
            except Exception:
                pass

            # Все ссылки на задания собираем одним запросом к странице (а не по одной)
            raw_links = await page.eval_on_selector_all(
                "a[href*='/mod/assign/view.php']",
                "els => els.map(e => ({ name: (e.innerText || '').trim(), url: e.href }))"
            )

            assignments = []
            seen_urls = set()
            to_check = []

            for item in raw_links:
                name = (item.get("name") or "").strip()
                url = item.get("url")
                if name and url and url not in seen_urls:
                    seen_urls.add(url)
                    clean_name = name.replace("Завдання", "").strip()
                    assignments.append({"name": clean_name, "id": url.split("id=")[-1], "done": False})
                    to_check.append(url)

            # Статусы всех заданий проверяем параллельно (раньше — по очереди, по ~2-3 секунды на каждое)
            if to_check:
                try:
                    statuses = await page.evaluate(ASSIGN_STATUS_JS, to_check)
                    for item, done in zip(assignments, statuses):
                        item["done"] = bool(done)
                except Exception:
                    pass

            anim_task.cancel()
            try:
                await loading_msg.delete()
            except:
                pass

            if not assignments:
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t["back_to_courses"], callback_data="back_to_courses")]])
                msg = await message_obj.answer(t["no_tasks"], reply_markup=keyboard, parse_mode="HTML")
                await state.update_data(task_msg_ids=[msg.message_id])
                return

            keyboard_buttons = []
            for item in assignments[:MAX_INLINE_BUTTONS - 1]:
                status_icon = "✅" if item["done"] else "❌"
                btn_text = f"{status_icon} {item['name']}" if len(status_icon + " " + item['name']) < 35 else f"{status_icon} {item['name'][:32]}..."
                keyboard_buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"assign_{item['id']}")])
            
            keyboard_buttons.append([InlineKeyboardButton(text=t["back_to_courses"], callback_data="back_to_courses")])
            
            keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)

            msg = await message_obj.answer(
                t["tasks_header"].format(course_name=html.escape(course_name)),
                reply_markup=keyboard, parse_mode="HTML"
            )
            await state.update_data(task_msg_ids=[msg.message_id])

        except Exception as e:
            anim_task.cancel()
            await message_obj.answer(t["err_course"], reply_markup=get_kb(lang), parse_mode="HTML")
        finally:
            await browser.close()

@dp.callback_query(F.data.startswith("course_"))
async def process_course_selection(callback: CallbackQuery, state: FSMContext):
    course_id = callback.data.split("_")[1]
    await show_assignments_page(callback.message, state, course_id)

@dp.callback_query(F.data == "back_to_assignments")
async def back_to_assignments_list(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    course_id = data.get("current_course_id")
    
    msg_ids = data.get("task_msg_ids", [])
    for m_id in msg_ids:
        try:
            await callback.bot.delete_message(chat_id=callback.message.chat.id, message_id=m_id)
        except:
            pass
    await state.update_data(task_msg_ids=[])

    try:
        await callback.message.delete()
    except:
        pass

    if not course_id:
        await back_to_courses(callback, state)
        return
    await show_assignments_page(callback.message, state, course_id)


async def show_assignment(message_obj, state: FSMContext, assign_id: str):
    """Показывает карточку задания (описание, статус, файлы, кнопки действий).
    Принимает объект сообщения (а не CallbackQuery), чтобы его можно было вызывать откуда угодно."""
    assign_url = f"https://moodle.zieit.zp.ua/mod/assign/view.php?id={assign_id}"

    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    username = data.get("username")
    password = data.get("password")
    course_name = data.get("current_course_name", t["default_course"])

    await state.update_data(current_assign_id=assign_id)
    # Если пользователь нажал «Отменить» во время загрузки файлов, выходим из режима загрузки
    await state.set_state(None)

    # Убираем все ранее показанные сообщения этого задания (карточка, файлы, итог отправки)
    await safe_delete_messages(message_obj.bot, message_obj.chat.id, data.get("task_msg_ids", []))
    await state.update_data(task_msg_ids=[])

    loading_msg = await message_obj.answer(f"{t['anim_load_task']}\n\n", parse_mode="HTML")
    anim_task = asyncio.create_task(run_animation(loading_msg, t['anim_load_task']))
    sent_msg_ids = [loading_msg.message_id]

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        await block_heavy_resources(context)
        page = await context.new_page()

        try:
            await moodle_login_fast(page, username, password)

            await page.goto(assign_url, wait_until="domcontentloaded")
            try:
                await page.wait_for_selector("#region-main", state="attached", timeout=5000)
            except Exception:
                pass

            task_data = await page.evaluate(TASK_DATA_JS, {
                "defTitle": t["default_title"],
                "noDesc": t["no_description"],
                "defStatus": t["default_status"],
                "defTeacherFile": t["default_teacher_file"],
                "defStudentFile": t["default_student_file"],
            })

            anim_task.cancel()
            try:
                await loading_msg.delete()
                sent_msg_ids.remove(loading_msg.message_id)
            except:
                pass
            
            full_msg = t["task_card"].format(
                course_name=html.escape(course_name),
                assign_title=html.escape(task_data['assign_title']),
                description=html.escape(task_data['description']),
                status_info=html.escape(task_data['status_info'])
            )
            msg_main = await message_obj.answer(full_msg, parse_mode="HTML")
            sent_msg_ids.append(msg_main.message_id)

            t_files = task_data["teacher_files"]
            if len(t_files) > 1:
                media_group = []
                for idx, tf in enumerate(t_files):
                    caption = t["teacher_file_multi"] if idx == 0 else None
                    media_group.append(InputMediaDocument(media=URLInputFile(tf["url"], filename=tf["name"]), caption=caption))
                try:
                    res_msgs = await message_obj.answer_media_group(media=media_group)
                    for rm in res_msgs:
                        sent_msg_ids.append(rm.message_id)
                except Exception:
                    for tf in t_files:
                        rm = await message_obj.answer_document(URLInputFile(tf["url"], filename=tf["name"]))
                        sent_msg_ids.append(rm.message_id)
            elif len(t_files) == 1:
                try:
                    rm = await message_obj.answer_document(
                        URLInputFile(t_files[0]["url"], filename=t_files[0]["name"]),
                        caption=t["teacher_file_single"], parse_mode="HTML"
                    )
                    sent_msg_ids.append(rm.message_id)
                except Exception:
                    pass

            s_files = task_data["student_files"]
            if len(s_files) > 1:
                media_group = []
                for idx, sf in enumerate(s_files):
                    caption = t["student_file_multi"] if idx == 0 else None
                    media_group.append(InputMediaDocument(media=URLInputFile(sf["url"], filename=sf["name"]), caption=caption))
                try:
                    res_msgs = await message_obj.answer_media_group(media=media_group)
                    for rm in res_msgs:
                        sent_msg_ids.append(rm.message_id)
                except Exception:
                    for sf in s_files:
                        rm = await message_obj.answer_document(URLInputFile(sf["url"], filename=sf["name"]))
                        sent_msg_ids.append(rm.message_id)
            elif len(s_files) == 1:
                try:
                    rm = await message_obj.answer_document(
                        URLInputFile(s_files[0]["url"], filename=s_files[0]["name"]),
                        caption=t["student_file_single"], parse_mode="HTML"
                    )
                    sent_msg_ids.append(rm.message_id)
                except Exception:
                    pass

            has_submission = len(s_files) > 0

            buttons = [
                [InlineKeyboardButton(text=t["btn_attach_files"], callback_data=f"upload_{assign_id}")]
            ]
            if has_submission:
                buttons.append([InlineKeyboardButton(text=t["btn_delete_work"], callback_data=f"delconf_{assign_id}")])
            
            buttons.append([InlineKeyboardButton(text=t["btn_back_tasks"], callback_data="back_to_assignments")])
            
            keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
            msg_actions = await message_obj.answer(t["actions_prompt"], reply_markup=keyboard, parse_mode="HTML")
            sent_msg_ids.append(msg_actions.message_id)

            await state.update_data(task_msg_ids=sent_msg_ids)

        except Exception as e:
            anim_task.cancel()
            await message_obj.answer(t["err_generic"].format(e=e))
        finally:
            await browser.close()


@dp.callback_query(F.data.startswith("assign_"))
async def process_assignment_selection(callback: CallbackQuery, state: FSMContext):
    assign_id = callback.data.split("_")[1]
    try:
        await callback.message.delete()
    except:
        pass
    await show_assignment(callback.message, state, assign_id)


def get_upload_keyboard(files_list, assign_id, t):
    buttons = []
    for idx, f in enumerate(files_list):
        short_name = f['file_name'] if len(f['file_name']) < 22 else f['file_name'][:20] + "..."
        buttons.append([InlineKeyboardButton(text=t["btn_delete_file"].format(name=short_name), callback_data=f"delfile_{idx}")])
    
    buttons.append([InlineKeyboardButton(text=t["btn_send_work"], callback_data="finish_upload")])
    buttons.append([InlineKeyboardButton(text=t["btn_cancel"], callback_data=f"assign_{assign_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def build_upload_text(files_list, t):
    files_text = "\n".join([f"• <code>{html.escape(f['file_name'])}</code>" for f in files_list]) if files_list else t["no_files_yet"]
    return t["upload_added"].format(count=len(files_list), files=files_text)

@dp.callback_query(F.data.startswith("upload_"))
async def start_upload_process(callback: CallbackQuery, state: FSMContext):
    assign_id = callback.data.split("_")[1]
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    
    msg_ids = data.get("task_msg_ids", [])
    for m_id in msg_ids:
        try:
            await callback.bot.delete_message(chat_id=callback.message.chat.id, message_id=m_id)
        except:
            pass
    await state.update_data(task_msg_ids=[])

    await state.update_data(current_assign_id=assign_id, upload_files=[], last_upload_msg_id=None)
    await state.set_state(UploadingState.waiting_for_files)
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["btn_send_work"], callback_data="finish_upload")],
        [InlineKeyboardButton(text=t["btn_cancel"], callback_data=f"assign_{assign_id}")]
    ])
    msg = await callback.message.answer(t["upload_prompt"], reply_markup=keyboard, parse_mode="HTML")
    try:
        await callback.message.delete()
    except:
        pass
    await state.update_data(last_upload_msg_id=msg.message_id)

@dp.message(UploadingState.waiting_for_files, F.document | F.photo)
async def collect_uploaded_files(message: Message, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    files_list = data.get("upload_files", [])
    last_msg_id = data.get("last_upload_msg_id")
    assign_id = data.get("current_assign_id")

    file_id = None
    file_name = "file"

    if message.document:
        file_id = message.document.file_id
        file_name = message.document.file_name or f"file_{file_id[:8]}"
    elif message.photo:
        file_id = message.photo[-1].file_id
        file_name = f"photo_{file_id[:8]}.jpg"

    try:
        await message.delete()
    except:
        pass

    if file_id:
        files_list.append({"file_id": file_id, "file_name": file_name})
        await state.update_data(upload_files=files_list)

        if last_msg_id:
            try:
                await message.bot.delete_message(chat_id=message.chat.id, message_id=last_msg_id)
            except:
                pass

        keyboard = get_upload_keyboard(files_list, assign_id, t)
        new_msg = await message.answer(
            build_upload_text(files_list, t),
            reply_markup=keyboard, parse_mode="HTML"
        )
        await state.update_data(last_upload_msg_id=new_msg.message_id)

@dp.callback_query(F.data.startswith("delfile_"), UploadingState.waiting_for_files)
async def delete_collected_file(callback: CallbackQuery, state: FSMContext):
    file_idx = int(callback.data.split("_")[1])
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    files_list = data.get("upload_files", [])
    assign_id = data.get("current_assign_id")

    if 0 <= file_idx < len(files_list):
        removed = files_list.pop(file_idx)
        await state.update_data(upload_files=files_list)
        await callback.answer(t["file_deleted"].format(filename=removed['file_name']))

    keyboard = get_upload_keyboard(files_list, assign_id, t)

    await callback.message.edit_text(
        build_upload_text(files_list, t),
        reply_markup=keyboard, parse_mode="HTML"
    )


async def moodle_submit_files(username, password, assign_id, paths, default_name="file"):
    """Загружает файлы в задание Moodle. Возвращает список сданных файлов или кидает исключение."""
    base = "https://moodle.zieit.zp.ua"
    view_url = f"{base}/mod/assign/view.php?id={assign_id}"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = None
        try:
            context = await browser.new_context()
            page = await context.new_page()
            page.set_default_timeout(20000)

            await moodle_login_fast(page, username, password)
            if "/login/" in page.url:
                raise MoodleError("err_submit_login")

            # Сразу открываем форму «Здати роботу», без поиска кнопки
            await page.goto(view_url + "&action=editsubmission", wait_until="domcontentloaded")
            try:
                await page.wait_for_selector(".filemanager .fp-btn-add a", timeout=15000)
            except Exception:
                raise MoodleError("err_form_closed")

            for path in paths:
                name = os.path.basename(path)

                # 1) кнопка «Додати...»
                await page.click(".filemanager .fp-btn-add a")

                # 2) вкладка «Завантажити файл» (именно пункт списка, а не контейнер)
                repo = page.locator(".fp-repo-area .fp-repo").filter(
                    has_text=re.compile("Завантажити файл|Upload a file|Загрузить файл", re.I)
                )
                await repo.first.wait_for(state="visible")
                await repo.first.click()

                # 3) выбираем файл и жмём «Завантажити цей файл»
                file_input = page.locator(".fp-upload-form input[type='file']").first
                await file_input.wait_for(state="attached")
                await file_input.set_input_files(path)
                await page.click(".fp-upload-btn")

                # 4) если файл с таким именем уже есть — перезаписываем
                try:
                    await page.click(".fp-dlg-butoverwrite", timeout=2500)
                except Exception:
                    pass

                # 5) ждём, пока файл появится в списке менеджера файлов
                try:
                    await page.locator(".filemanager .fp-filename", has_text=name).first.wait_for(
                        state="visible", timeout=30000
                    )
                except Exception:
                    await page.wait_for_timeout(2000)

            # Сохраняем и ждём перехода на страницу задания
            async with page.expect_navigation():
                await page.click("#id_submitbutton")

            # Если в курсе включена «Надіслати завдання» (черновик → отправка) — подтверждаем
            await page.goto(view_url, wait_until="domcontentloaded")
            try:
                submit_btn = page.get_by_role(
                    "button", name=re.compile("Надіслати завдання|Відправити завдання|Подати завдання|Submit assignment", re.I)
                )
                if await submit_btn.count() > 0:
                    async with page.expect_navigation():
                        await submit_btn.first.click()
                    confirm_btn = page.get_by_role("button", name=re.compile("Продовжити|Підтвердити|Continue", re.I))
                    if await confirm_btn.count() > 0:
                        async with page.expect_navigation():
                            await confirm_btn.first.click()
                    await page.goto(view_url, wait_until="domcontentloaded")
            except Exception:
                pass

            submitted = await page.eval_on_selector_all(
                'a[href*="assignsubmission_file"]',
                """(els, defName) => els.map(e => ({
                    name: (e.innerText || '').trim() || defName,
                    url: e.href + (e.href.includes('forcedownload=1') ? '' : (e.href.includes('?') ? '&' : '?') + 'forcedownload=1')
                }))""",
                default_name
            )
            uniq, seen = [], set()
            for f in submitted:
                if f["url"] not in seen:
                    seen.add(f["url"])
                    uniq.append(f)

            if not uniq:
                raise MoodleError("err_no_files_shown")
            return uniq

        except Exception:
            try:
                if page is not None:
                    await page.screenshot(path="debug_upload.png", full_page=True)  # для диагностики
            except Exception:
                pass
            raise
        finally:
            await browser.close()


async def send_submitted_files(message_obj, files, t, keyboard):
    """Отправляет сданные файлы. Кнопка «Назад до завдання» прикрепляется прямо к сообщению с файлом.
    У альбома (несколько файлов) кнопок быть не может, поэтому после него идёт подпись с кнопкой.
    Возвращает id отправленных сообщений."""
    ids = []

    if len(files) == 1:
        try:
            rm = await message_obj.answer_document(
                URLInputFile(files[0]["url"], filename=files[0]["name"]),
                caption=t["student_file_single"], reply_markup=keyboard, parse_mode="HTML"
            )
            ids.append(rm.message_id)
            return ids
        except Exception:
            pass
    elif len(files) > 1:
        media_group = [
            InputMediaDocument(media=URLInputFile(sf["url"], filename=sf["name"]))
            for sf in files
        ]
        try:
            res_msgs = await message_obj.answer_media_group(media=media_group)
            ids.extend(rm.message_id for rm in res_msgs)
        except Exception:
            for sf in files:
                try:
                    rm = await message_obj.answer_document(URLInputFile(sf["url"], filename=sf["name"]))
                    ids.append(rm.message_id)
                except Exception:
                    pass

    # Подпись с кнопкой (для альбома, а также если файл не удалось отправить)
    label = t["student_file_multi"] if len(files) > 1 else t["student_file_single"]
    rm = await message_obj.answer(label, reply_markup=keyboard, parse_mode="HTML")
    ids.append(rm.message_id)
    return ids


@dp.callback_query(F.data == "finish_upload", UploadingState.waiting_for_files)
async def finish_upload_process(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    files_list = data.get("upload_files", [])
    assign_id = data.get("current_assign_id")
    username = data.get("username")
    password = data.get("password")

    if not files_list:
        await callback.answer(t["no_files"], show_alert=True)
        return

    status_msg = await callback.message.edit_text(f"{t['anim_upload']}\n\n", parse_mode="HTML")
    anim_task = asyncio.create_task(run_animation(status_msg, t['anim_upload']))

    bot = callback.bot
    tmp_dir = tempfile.mkdtemp(prefix="upload_")
    saved_paths = []

    try:
        used_names = set()
        for f_info in files_list:
            file = await bot.get_file(f_info["file_id"])
            safe_name = os.path.basename(f_info["file_name"] or "file")
            if safe_name in used_names:
                stem, ext = os.path.splitext(safe_name)
                safe_name = f"{stem}_{len(used_names)}{ext}"
            used_names.add(safe_name)
            local_path = os.path.join(tmp_dir, safe_name)   # имя файла без префикса temp_
            await bot.download(file, destination=local_path)
            saved_paths.append(local_path)

        submitted_files = await moodle_submit_files(
            username, password, assign_id, saved_paths, default_name=t["default_student_file"]
        )

        anim_task.cancel()
        await state.set_state(None)
        try:
            await status_msg.delete()
        except:
            pass

        sent_ids = []
        msg_ok = await callback.message.answer(t["upload_success"], reply_markup=get_kb(lang), parse_mode="HTML")
        sent_ids.append(msg_ok.message_id)

        # Кнопка «Назад до завдання» — под сообщением «Ваш відправлений файл», без отдельного сообщения «Що Ви хочете зробити?»
        sent_ids.extend(
            await send_submitted_files(callback.message, submitted_files, t, back_to_task_kb(t, assign_id))
        )

        # Запоминаем все сообщения, чтобы убрать их при возврате к заданию
        await state.update_data(task_msg_ids=sent_ids)

    except Exception as e:
        anim_task.cancel()
        logging.exception("Ошибка отправки работы в Moodle")
        if isinstance(e, MoodleError):
            err_text = t.get(e.key, str(e))
        else:
            err_text = str(e)
        try:
            await callback.message.edit_text(
                f"{t['upload_error']}\n<i>{html.escape(err_text)[:200]}</i>",
                reply_markup=get_upload_keyboard(files_list, assign_id, t),
                parse_mode="HTML"
            )
        except Exception:
            pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

@dp.callback_query(F.data.startswith("delconf_"))
async def confirm_delete_assignment(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    assign_id = callback.data.split("_")[1]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["btn_yes_delete"], callback_data=f"deldone_{assign_id}")],
        [InlineKeyboardButton(text=t["btn_cancel"], callback_data=f"assign_{assign_id}")]
    ])
    await callback.message.edit_text(
        t["del_confirm"],
        reply_markup=keyboard, parse_mode="HTML"
    )


async def moodle_remove_submission(username, password, assign_id):
    """Удаляет сданную работу в Moodle и проверяет, что файлов в задании действительно не осталось."""
    base = "https://moodle.zieit.zp.ua"
    view_url = f"{base}/mod/assign/view.php?id={assign_id}"

    remove_re = re.compile(
        r"Видалити подання|Видалити завдання|Видалити роботу|Видалити відповідь|Remove submission|Удалить ответ",
        re.I
    )
    confirm_re = re.compile(r"^\s*(Продовжити|Підтвердити|Так|Continue|Yes)\s*$", re.I)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = None
        try:
            context = await browser.new_context()
            page = await context.new_page()
            page.set_default_timeout(20000)

            await moodle_login_fast(page, username, password)
            if "/login/" in page.url:
                raise MoodleError("err_submit_login")

            await page.goto(view_url, wait_until="domcontentloaded")

            # 1) Кнопка/ссылка «Видалити подання» (текст в Moodle именно такой, а не «Видалити завдання»)
            remove_el = page.get_by_role("button", name=remove_re)
            if await remove_el.count() == 0:
                remove_el = page.get_by_role("link", name=remove_re)

            if await remove_el.count() > 0:
                async with page.expect_navigation():
                    await remove_el.first.click()
            else:
                # Запасной вариант — прямой переход на страницу удаления
                await page.goto(view_url + "&action=removesubmission", wait_until="domcontentloaded")

            # 2) Страница подтверждения: «Продовжити»
            confirm = page.get_by_role("button", name=confirm_re)
            if await confirm.count() > 0:
                async with page.expect_navigation():
                    await confirm.first.click()
            else:
                submitted_form = await page.evaluate("""() => {
                    let form = document.querySelector('form[action*="removesubmission"]');
                    if (form) { form.submit(); return true; }
                    return false;
                }""")
                if not submitted_form:
                    raise MoodleError("del_error_moodle")
                await page.wait_for_load_state("domcontentloaded")

            # 3) Проверяем результат: сданных файлов быть не должно
            await page.goto(view_url, wait_until="domcontentloaded")
            left = await page.locator('a[href*="assignsubmission_file"]').count()
            if left > 0:
                raise MoodleError("del_error_moodle")

        except Exception:
            try:
                if page is not None:
                    await page.screenshot(path="debug_delete.png", full_page=True)  # для диагностики
            except Exception:
                pass
            raise
        finally:
            await browser.close()


@dp.callback_query(F.data.startswith("deldone_"))
async def execute_delete_assignment(callback: CallbackQuery, state: FSMContext):
    assign_id = callback.data.split("_")[1]
    data = await state.get_data()
    lang = get_user_lang(data)
    t = TEXTS[lang]
    username = data.get("username")
    password = data.get("password")

    status_msg = await callback.message.edit_text(f"{t['anim_delete']}\n\n", parse_mode="HTML")
    anim_task = asyncio.create_task(run_animation(status_msg, t['anim_delete']))

    try:
        await moodle_remove_submission(username, password, assign_id)
    except Exception as e:
        anim_task.cancel()
        logging.exception("Ошибка удаления работы в Moodle")
        err_key = e.key if isinstance(e, MoodleError) and e.key == "del_error_moodle" else "del_error"
        try:
            # Сообщения задания НЕ трогаем — просто показываем ошибку и кнопку возврата
            await status_msg.edit_text(
                t[err_key],
                reply_markup=back_to_task_kb(t, assign_id),
                parse_mode="HTML"
            )
        except Exception:
            pass
        return

    anim_task.cancel()

    # Работа удалена в Moodle — убираем старые сообщения задания и показываем обновлённую карточку
    data = await state.get_data()
    await safe_delete_messages(callback.bot, callback.message.chat.id, data.get("task_msg_ids", []))
    await state.update_data(task_msg_ids=[])
    try:
        await status_msg.delete()
    except Exception:
        pass

    await show_assignment(callback.message, state, assign_id)

async def main():
    bot = Bot(token=TOKEN)
    print("Telegram-бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
