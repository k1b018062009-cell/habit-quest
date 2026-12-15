import os, json, hmac, hashlib, urllib.parse, sqlite3, asyncio, time
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from html import escape
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ParseMode

BOT_TOKEN = os.getenv('BOT_TOKEN', '')
WEBAPP_URL = os.getenv('WEBAPP_URL', '')
DB_PATH = os.getenv('DB_PATH', 'habit_quest.sqlite3')
if not BOT_TOKEN:
    raise RuntimeError('Set BOT_TOKEN environment variable')
if not WEBAPP_URL.startswith('https://'):
    raise RuntimeError('WEBAPP_URL must be a public HTTPS URL')

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


def db():
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    return c


def today_for(offset=0):
    # offset is minutes east of UTC, as sent by the browser.
    return (datetime.now(timezone.utc) + timedelta(minutes=offset)).date().isoformat()


def init_db():
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(
          user_id INTEGER PRIMARY KEY, coins INTEGER NOT NULL DEFAULT 50,
          xp INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
          first_name TEXT NOT NULL DEFAULT 'Игрок', username TEXT NOT NULL DEFAULT '',
          photo_url TEXT NOT NULL DEFAULT '', streak INTEGER NOT NULL DEFAULT 0,
          last_completed_date TEXT NOT NULL DEFAULT '', timezone_offset INTEGER NOT NULL DEFAULT 0,
          reminder_time TEXT NOT NULL DEFAULT '20:00', reminder_enabled INTEGER NOT NULL DEFAULT 0,
          last_reminder_date TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS habits(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          title TEXT NOT NULL, reward INTEGER NOT NULL, day TEXT NOT NULL,
          done INTEGER NOT NULL DEFAULT 0, claimed INTEGER NOT NULL DEFAULT 0,
          FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS purchases(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          title TEXT NOT NULL, price INTEGER NOT NULL, bought_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rewards(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          title TEXT NOT NULL, price INTEGER NOT NULL, icon TEXT NOT NULL DEFAULT '🎁',
          active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS achievements(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          code TEXT NOT NULL, title TEXT NOT NULL, earned_at TEXT NOT NULL,
          UNIQUE(user_id, code)
        );
        CREATE TABLE IF NOT EXISTS activity(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          kind TEXT NOT NULL, title TEXT NOT NULL, amount INTEGER NOT NULL DEFAULT 0,
          happened_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_habits_user_day ON habits(user_id, day);
        CREATE INDEX IF NOT EXISTS idx_users_xp ON users(xp DESC);
        ''')
        # Migrate databases created by the first version.
        cols = {r['name'] for r in c.execute('PRAGMA table_info(users)').fetchall()}
        additions = {
            'xp': "INTEGER NOT NULL DEFAULT 0", 'first_name': "TEXT NOT NULL DEFAULT 'Игрок'",
            'username': "TEXT NOT NULL DEFAULT ''", 'photo_url': "TEXT NOT NULL DEFAULT ''",
            'streak': 'INTEGER NOT NULL DEFAULT 0', 'last_completed_date': "TEXT NOT NULL DEFAULT ''",
            'timezone_offset': 'INTEGER NOT NULL DEFAULT 0', 'reminder_time': "TEXT NOT NULL DEFAULT '20:00'",
            'reminder_enabled': 'INTEGER NOT NULL DEFAULT 0', 'last_reminder_date': "TEXT NOT NULL DEFAULT ''"
        }
        for col, definition in additions.items():
            if col not in cols:
                c.execute(f'ALTER TABLE users ADD COLUMN {col} {definition}')


def verify_init_data(init_data: str):
    if not init_data:
        raise HTTPException(401, 'Открой приложение через Telegram-бота')
    try:
        pairs = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop('hash')
        auth_date = int(pairs['auth_date'])
        if abs(int(time.time()) - auth_date) > 86400:
            raise ValueError('Expired')
        check = '\n'.join(f'{k}={v}' for k, v in sorted(pairs.items()))
        secret = hmac.new(b'WebAppData', BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError('Bad hash')
        u = json.loads(pairs['user'])
        return u
    except Exception:
        raise HTTPException(401, 'Не удалось проверить сессию Telegram. Перезапусти приложение.')


def ensure_user(user, offset=0):
    uid = int(user['id'])
    first = (user.get('first_name') or 'Игрок')[:64]
    username = (user.get('username') or '')[:64]
    photo = (user.get('photo_url') or '')[:500]
    with db() as c:
        c.execute('INSERT OR IGNORE INTO users(user_id,created_at,first_name,username,photo_url) VALUES(?,?,?,?,?)',
                  (uid, today_for(offset), first, username, photo))
        c.execute('UPDATE users SET first_name=?, username=?, photo_url=? WHERE user_id=?', (first, username, photo, uid))
        day = today_for(offset)
        count = c.execute('SELECT COUNT(*) FROM habits WHERE user_id=? AND day=?', (uid, day)).fetchone()[0]
        if count == 0:
            defaults = [('Выпить достаточно воды', 10), ('Сделать зарядку', 15),
                        ('Прочитать 10 страниц', 15), ('Выучить что-то новое', 20),
                        ('Лечь спать вовремя', 20)]
            c.executemany('INSERT INTO habits(user_id,title,reward,day) VALUES(?,?,?,?)',
                          [(uid, t, r, day) for t, r in defaults])
        reward_count = c.execute('SELECT COUNT(*) FROM rewards WHERE user_id=?', (uid,)).fetchone()[0]
        if reward_count == 0:
            defaults = [('Дополнительный час игр', 50, '🎮'), ('Любимый десерт', 80, '🍰'),
                        ('День без обязанностей', 200, '🌴'), ('Покупка для себя', 300, '🎁')]
            c.executemany('INSERT INTO rewards(user_id,title,price,icon) VALUES(?,?,?,?)',
                          [(uid, t, p, i) for t, p, i in defaults])


def user_from_request(request: Request):
    user = verify_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    try:
        offset = max(-720, min(840, int(request.headers.get('X-Timezone-Offset', '0'))))
    except ValueError:
        offset = 0
    ensure_user(user, offset)
    return int(user['id'])


def award_achievement(c, uid, code, title, day):
    c.execute('INSERT OR IGNORE INTO achievements(user_id,code,title,earned_at) VALUES(?,?,?,?)',
              (uid, code, title, day))


def profile_payload(row):
    xp = row['xp']
    level = xp // 100 + 1
    return {'user_id': row['user_id'], 'first_name': row['first_name'], 'username': row['username'],
            'photo_url': row['photo_url'], 'coins': row['coins'], 'xp': xp, 'level': level,
            'xp_in_level': xp % 100, 'streak': row['streak'],
            'reminder_time': row['reminder_time'], 'reminder_enabled': bool(row['reminder_enabled']),
            'timezone_offset': row['timezone_offset']}


@dp.message(CommandStart())
async def start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text='Открыть HABIT QUEST', web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer(
        '🎯 <b>HABIT QUEST</b>\n\nПрокачивай привычки, получай опыт и монеты, собирай достижения и соревнуйся с другими игроками.\n\nНажми кнопку, чтобы открыть приложение.',
        reply_markup=kb, parse_mode=ParseMode.HTML)


@dp.message()
async def help_message(message: Message):
    await message.answer('Нажми /start, чтобы открыть HABIT QUEST.')


async def reminder_loop():
    while True:
        try:
            now = datetime.now(timezone.utc)
            with db() as c:
                users = c.execute('SELECT user_id, timezone_offset, reminder_time, last_reminder_date FROM users WHERE reminder_enabled=1').fetchall()
            for u in users:
                local = now + timedelta(minutes=u['timezone_offset'])
                day = local.date().isoformat()
                if local.strftime('%H:%M') == u['reminder_time'] and u['last_reminder_date'] != day:
                    with db() as c:
                        remaining = c.execute('SELECT COUNT(*) FROM habits WHERE user_id=? AND day=? AND done=0',
                                              (u['user_id'], day)).fetchone()[0]
                        c.execute('UPDATE users SET last_reminder_date=? WHERE user_id=?', (day, u['user_id']))
                    if remaining:
                        try:
                            await bot.send_message(u['user_id'], f'⏰ Напоминание HABIT QUEST\nУ тебя осталось целей на сегодня: <b>{remaining}</b>. Загляни в приложение!', parse_mode=ParseMode.HTML,
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Открыть цели', web_app=WebAppInfo(url=WEBAPP_URL))]]))
                        except Exception:
                            pass
        except Exception as e:
            print('Reminder loop error:', repr(e))
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    poll_task = asyncio.create_task(dp.start_polling(bot))
    reminder_task = asyncio.create_task(reminder_loop())
    yield
    reminder_task.cancel()
    await dp.stop_polling()
    poll_task.cancel()
    await bot.session.close()

app = FastAPI(title='HABIT QUEST Telegram Mini App', lifespan=lifespan)
app.mount('/static', StaticFiles(directory='static'), name='static')


@app.get('/')
async def home():
    return FileResponse('static/index.html')


@app.get('/api/state')
async def state(request: Request):
    uid = user_from_request(request)
    offset = int(request.headers.get('X-Timezone-Offset', '0'))
    offset = max(-720, min(840, offset))
    day = today_for(offset)
    with db() as c:
        c.execute('UPDATE users SET timezone_offset=? WHERE user_id=?', (offset, uid))
        user = c.execute('SELECT * FROM users WHERE user_id=?', (uid,)).fetchone()
        habits = c.execute('SELECT id,title,reward,done,claimed FROM habits WHERE user_id=? AND day=? ORDER BY id', (uid, day)).fetchall()
        purchases = c.execute('SELECT id,title,price,bought_at FROM purchases WHERE user_id=? ORDER BY id DESC LIMIT 50', (uid,)).fetchall()
        rewards = c.execute('SELECT id,title,price,icon FROM rewards WHERE user_id=? AND active=1 ORDER BY id', (uid,)).fetchall()
        achievements = c.execute('SELECT code,title,earned_at FROM achievements WHERE user_id=? ORDER BY id DESC', (uid,)).fetchall()
        history = c.execute('SELECT kind,title,amount,happened_at FROM activity WHERE user_id=? ORDER BY id DESC LIMIT 40', (uid,)).fetchall()
    return {'profile': profile_payload(user), 'habits': [dict(x) for x in habits],
            'purchases': [dict(x) for x in purchases], 'rewards': [dict(x) for x in rewards],
            'achievements': [dict(x) for x in achievements], 'history': [dict(x) for x in history], 'today': day}


class HabitIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    reward: int = Field(ge=5, le=100)


@app.post('/api/habits')
async def add_habit(data: HabitIn, request: Request):
    uid = user_from_request(request)
    title = data.title.strip()
    if not title:
        raise HTTPException(400, 'Напиши название цели')
    offset = int(request.headers.get('X-Timezone-Offset', '0'))
    day = today_for(max(-720, min(840, offset)))
    with db() as c:
        cur = c.execute('INSERT INTO habits(user_id,title,reward,day) VALUES(?,?,?,?)', (uid, title, data.reward, day))
        row = c.execute('SELECT id,title,reward,done,claimed FROM habits WHERE id=?', (cur.lastrowid,)).fetchone()
    return dict(row)


class ToggleIn(BaseModel):
    done: bool


@app.patch('/api/habits/{habit_id}')
async def toggle_habit(habit_id: int, data: ToggleIn, request: Request):
    uid = user_from_request(request)
    offset = int(request.headers.get('X-Timezone-Offset', '0'))
    day = today_for(max(-720, min(840, offset)))
    result_message = ''
    with db() as c:
        row = c.execute('SELECT * FROM habits WHERE id=? AND user_id=? AND day=?', (habit_id, uid, day)).fetchone()
        if not row:
            raise HTTPException(404, 'Цель не найдена')
        if data.done and not row['claimed']:
            c.execute('UPDATE users SET coins=coins+?, xp=xp+10 WHERE user_id=?', (row['reward'], uid))
            c.execute('UPDATE habits SET done=1,claimed=1 WHERE id=?', (habit_id,))
            c.execute('INSERT INTO activity(user_id,kind,title,amount,happened_at) VALUES(?,?,?,?,?)',
                      (uid, 'goal', row['title'], row['reward'], day))
            u = c.execute('SELECT streak,last_completed_date FROM users WHERE user_id=?', (uid,)).fetchone()
            yesterday = (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()
            if u['last_completed_date'] != day:
                new_streak = u['streak'] + 1 if u['last_completed_date'] == yesterday else 1
                c.execute('UPDATE users SET streak=?,last_completed_date=? WHERE user_id=?', (new_streak, day, uid))
                result_message = f'🔥 Серия: {new_streak} дн.'
                milestone = {7: ('streak7', '7 дней подряд'), 14: ('streak14', '14 дней подряд'), 30: ('streak30', '30 дней подряд')}.get(new_streak)
                if milestone:
                    code, title = milestone
                    before = c.total_changes
                    award_achievement(c, uid, code, title, day)
                    if c.total_changes > before:
                        bonus = {7: 70, 14: 150, 30: 400}[new_streak]
                        c.execute('UPDATE users SET coins=coins+?, xp=xp+? WHERE user_id=?', (bonus, bonus, uid))
                        c.execute('INSERT INTO activity(user_id,kind,title,amount,happened_at) VALUES(?,?,?,?,?)',
                                  (uid, 'bonus', title, bonus, day))
                        result_message += f' Награда за серию: +{bonus} монет и опыта!'
            done_count = c.execute('SELECT COUNT(*) FROM habits WHERE user_id=? AND day=? AND done=1', (uid, day)).fetchone()[0]
            total_count = c.execute('SELECT COUNT(*) FROM habits WHERE user_id=? AND day=?', (uid, day)).fetchone()[0]
            if total_count and done_count == total_count:
                award_achievement(c, uid, 'perfect_day_' + day, 'Идеальный день', day)
        elif not data.done:
            c.execute('UPDATE habits SET done=0 WHERE id=?', (habit_id,))
        updated = c.execute('SELECT id,title,reward,done,claimed FROM habits WHERE id=?', (habit_id,)).fetchone()
        user = c.execute('SELECT coins,xp,streak FROM users WHERE user_id=?', (uid,)).fetchone()
    return {'habit': dict(updated), 'coins': user['coins'], 'xp': user['xp'], 'streak': user['streak'], 'message': result_message}


class RewardIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    price: int = Field(ge=1, le=100000)
    icon: str = Field(default='🎁', max_length=8)


@app.post('/api/rewards')
async def add_reward(data: RewardIn, request: Request):
    uid = user_from_request(request)
    title = data.title.strip()
    if not title:
        raise HTTPException(400, 'Напиши название награды')
    with db() as c:
        cur = c.execute('INSERT INTO rewards(user_id,title,price,icon) VALUES(?,?,?,?)', (uid, title, data.price, data.icon))
        row = c.execute('SELECT id,title,price,icon FROM rewards WHERE id=?', (cur.lastrowid,)).fetchone()
    return dict(row)


@app.delete('/api/rewards/{reward_id}')
async def delete_reward(reward_id: int, request: Request):
    uid = user_from_request(request)
    with db() as c:
        c.execute('UPDATE rewards SET active=0 WHERE id=? AND user_id=?', (reward_id, uid))
    return {'ok': True}


@app.post('/api/buy/{reward_id}')
async def buy_reward(reward_id: int, request: Request):
    uid = user_from_request(request)
    offset = int(request.headers.get('X-Timezone-Offset', '0'))
    day = today_for(max(-720, min(840, offset)))
    with db() as c:
        reward = c.execute('SELECT * FROM rewards WHERE id=? AND user_id=? AND active=1', (reward_id, uid)).fetchone()
        if not reward:
            raise HTTPException(404, 'Награда не найдена')
        user = c.execute('SELECT coins FROM users WHERE user_id=?', (uid,)).fetchone()
        if user['coins'] < reward['price']:
            raise HTTPException(400, 'Недостаточно монет')
        c.execute('UPDATE users SET coins=coins-? WHERE user_id=?', (reward['price'], uid))
        c.execute('INSERT INTO purchases(user_id,title,price,bought_at) VALUES(?,?,?,?)', (uid, reward['title'], reward['price'], day))
        c.execute('INSERT INTO activity(user_id,kind,title,amount,happened_at) VALUES(?,?,?,?,?)',
                  (uid, 'purchase', reward['title'], -reward['price'], day))
        remaining = user['coins'] - reward['price']
    return {'coins': remaining}


class ReminderIn(BaseModel):
    enabled: bool
    time: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    timezone_offset: int = Field(ge=-720, le=840)


@app.post('/api/reminder')
async def set_reminder(data: ReminderIn, request: Request):
    uid = user_from_request(request)
    with db() as c:
        c.execute('UPDATE users SET reminder_enabled=?, reminder_time=?, timezone_offset=?, last_reminder_date=? WHERE user_id=?',
                  (int(data.enabled), data.time, data.timezone_offset, '', uid))
    return {'ok': True, 'enabled': data.enabled, 'time': data.time}


@app.get('/api/leaderboard')
async def leaderboard(request: Request):
    uid = user_from_request(request)
    with db() as c:
        rows = c.execute('SELECT user_id,first_name,username,xp,streak FROM users ORDER BY xp DESC, coins DESC LIMIT 50').fetchall()
        rank = c.execute('SELECT COUNT(*)+1 AS rank FROM users WHERE xp>(SELECT xp FROM users WHERE user_id=?)', (uid,)).fetchone()['rank']
    return {'items': [{'user_id': r['user_id'], 'first_name': r['first_name'], 'username': r['username'],
                       'xp': r['xp'], 'level': r['xp']//100+1, 'streak': r['streak']} for r in rows], 'my_rank': rank}
