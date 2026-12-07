#!env python3
import requests
import os
import logging
import argparse
from bs4 import BeautifulSoup
from datetime import date, timedelta, datetime
from time import sleep
from multiprocess import Pool
import methods
from config import openweathermap_key

dir_path = os.path.dirname(os.path.realpath(__file__))
headers = {
    'User-Agent': "Mozilla/5.0 (compatible; ssturasp_bot/v0.1.3; https://t.me/ssturasp_bot; l27001@ezdomain.ru)"
}
logger = logging.getLogger(__name__)

def configure_logging(debug=False):
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.ERROR,
        format="%(asctime)s %(name)s.%(levelname)s: %(message)s",
        datefmt="%Y.%m.%d %H:%M:%S",
        force=True,
    )

def fetch_page(url, attempts=5):
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(url, headers=headers, timeout=5)
            if(response.status_code != 200):
                raise requests.HTTPError(f'Unexpected HTTP status: {response.status_code}')
            return response
        except requests.RequestException as e:
            logger.debug("Can't fetch %s (attempt %s/%s): %s", url, attempt, attempts, e, exc_info=True)
            if(attempt < attempts):
                sleep(5)
    return None

def normalize_lesson(row):
    def normalize_time(value):
        if(isinstance(value, timedelta)):
            return int(value.total_seconds())
        parts = [int(i) for i in str(value).split(":")]
        return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)

    return (
        str(row['weekday']), normalize_time(row['time_start']), normalize_time(row['time_end']),
        str(row['teacher']), int(row['lesson_num']), str(row['name']), str(row['type']), str(row['room'])
    )

def parse_groups():
    response = fetch_page("https://rasp.sstu.ru/")
    if(response is None):
        raise RuntimeError("Can't parse group list")
    page = BeautifulSoup(response.text, "html.parser")
    cards = page.find("div", id="raspStructure").findAll("div", class_="card")
    groups = []
    mysql = methods.Mysql(autocommit=False)
    try:
        for card in cards:
            institute = card.find("div", class_="institute").text.strip()
            for div in card.find("div", class_="card-body").findAll("div"):
                if("edu-form" in div.get("class")):
                    edu_form = div.text.strip()
                elif("group-type" in div.get("class")):
                    group_type = div.text.strip()
                elif("groups" in div.get("class")):
                    group_start = div.find("div", class_="group-start").text.strip()
                elif("group" in div.get("class")):
                    a = div.find("a")
                    group_id = int(a.get("href").split("/")[-1])
                    group_name = a.text.strip()
                    course = int(group_name[-2])
                    group = mysql.query("SELECT * FROM `groups` WHERE `name`=%s", (group_name, ))
                    if(not group):
                        db_group_id = mysql.query("INSERT INTO `groups` (`institute`, `form`, `type`, `group_start`, `name`, `sstu_id`, `course`) \
                            VALUES (%s, %s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE `sstu_id`=%s, `institute`=%s, `form`=%s, `type`=%s, `group_start`=%s, `name`=%s, `course`=%s, `last_appearance`=%s",
                            (institute, edu_form, group_type, group_start, group_name, group_id, course, group_id, institute, edu_form, group_type, group_start, group_name, course, datetime.now().isoformat()), lastrow=True)
                    else:
                        if(group['sstu_id']):
                            dgroup = mysql.query("SELECT `id` FROM `groups` WHERE `sstu_id`=%s AND `id`!=%s", (group_id, group['id']))
                            if(dgroup):
                                mysql.query("UPDATE `groups` SET `sstu_id`=NULL WHERE `id`=%s", (dgroup['id'], ))
                        mysql.query("UPDATE `groups` SET `last_appearance`=%s, `sstu_id`=%s WHERE `id`=%s", (datetime.now().isoformat(), group_id, group['id']))
                        db_group_id = group['id']
                    groups.append(db_group_id)
        del_date = (date.today() - timedelta(days=7)).isoformat()
        mysql.query("DELETE FROM `groups` WHERE `last_appearance` <= %s", (del_date, ))
        mysql.query("DELETE FROM `lessons` WHERE `date` <= %s", (del_date, ))
        mysql.commit()
    finally:
        mysql.close()
    return groups

def parse_rasp(group):
    mysql = methods.Mysql(autocommit=False)
    try:
        sstugroup = mysql.query("SELECT sstu_id FROM groups WHERE id=%s", (group, ))
        if(not sstugroup):
            return
        response = fetch_page(f"https://rasp.sstu.ru/rasp/group/{sstugroup['sstu_id']}")
        if(response is None):
            logger.debug("Skipping group #%s: schedule unavailable", group)
            return
        page = BeautifulSoup(response.text, "html.parser")
        if(page is None):
            return
        days = page.findAll("div", class_="day")
        for day in days:
            if("day-color-red" in day.get("class") or "day-color-blue" in day.get("class") or "day-header-empty" in day.get("class")): continue
            day_header = day.find("div", class_="day-header")
            if("day-header-hour" in day_header.get("class")): continue
            day_header = day_header.find("div").contents
            lesson_day = [day_header[0].text, [int(i) for i in day_header[1].text.split(".")]]
            cur_date = date.today()
            if(lesson_day[1][0] == 1 and cur_date.month == 12):
                cur_date = cur_date.replace(year=cur_date.year + 1)
            cur_date = cur_date.replace(day=lesson_day[1][0], month=lesson_day[1][1]).isoformat()
            lesson_num = 1
            parsed_lessons = []
            for div in day.findAll("div", class_="day-lesson"):
                if("day-lesson-empty" not in div.get("class")):
                    lesson_hours = div.find("div", class_="lesson-hour").text.strip().replace("\u2014", "").split(" - ")
                    lesson_name = div.find("div", class_="lesson-name").text.strip()
                    lesson_type = div.find("div", class_="lesson-type").text.strip()
                    lesson_room = [i.text.strip().replace("_", "") for i in div.findAll("div", class_="lesson-room")]
                    lesson_teacher = [i.text.strip() for i in div.findAll("div", class_="lesson-teacher")]
                    try: lesson_room.remove("")
                    except ValueError: pass
                    lesson_room = " ".join(lesson_room)
                    lesson_teacher = "/".join(lesson_teacher)
                    if(lesson_teacher in ("", "/")): lesson_teacher = "Нет данных"
                    parsed_lessons.append({
                        "weekday": lesson_day[0], "time_start": lesson_hours[0], "time_end": lesson_hours[1],
                        "teacher": lesson_teacher, "lesson_num": lesson_num, "name": lesson_name,
                        "type": lesson_type, "room": lesson_room
                    })
                lesson_num += 1

            existing_lessons = mysql.query(
                "SELECT `weekday`, `time_start`, `time_end`, `teacher`, `lesson_num`, `name`, `type`, `room` "
                "FROM `lessons` WHERE `date` = %s AND `group_id` = %s ORDER BY `lesson_num`",
                (cur_date, group), fetchall=True
            )
            if([normalize_lesson(i) for i in existing_lessons] == [normalize_lesson(i) for i in parsed_lessons]):
                continue

            mysql.query("DELETE FROM `lessons` WHERE `date` = %s AND `group_id` = %s", (cur_date, group))
            for lesson in parsed_lessons:
                mysql.query("INSERT INTO `lessons` (`date`, `weekday`, `time_start`, `time_end`, `teacher`, `lesson_num`, `name`, `type`, `room`, `group_id`) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (cur_date, lesson['weekday'], lesson['time_start'], lesson['time_end'], lesson['teacher'],
                    lesson['lesson_num'], lesson['name'], lesson['type'], lesson['room'], group))
        mysql.commit()
    finally:
        mysql.close()

def parse_weather():
    if(openweathermap_key == None):
        return 0
    response = requests.get(f"https://api.openweathermap.org/data/2.5/forecast?appid={openweathermap_key}&units=metric&lat=51.530018&lon=46.034683&lang=ru", headers=headers)
    if(response.status_code != 200):
        logger.debug("Weather unavailable: HTTP status %s", response.status_code)
        return 0
    data = response.json()
    mysql = methods.Mysql(autocommit=False)
    try:
        for n in data['list']:
            mysql.query("REPLACE INTO `weather` (`date`, `temp`, `weather`, `weather_main`, `weather_icon`) VALUES (%s, %s, %s, %s, %s)",
                (datetime.fromtimestamp(n['dt']), int(round(n['main']['temp'])), n['weather'][0]['description'].title(), n['weather'][0]['main'], n['weather'][0]['icon']))
        del_date = (date.today() - timedelta(days=2)).isoformat()
        mysql.query("DELETE FROM `weather` WHERE `date` <= %s", (del_date, ))
        mysql.commit()
    finally:
        mysql.close()

def notify_tomorrow():
    mysql = methods.Mysql()
    try:
        Tg = methods.Tg()
        groups = mysql.query("SELECT group_id AS id, COUNT(*) AS count FROM `group_subs` WHERE subscribe = 1 GROUP BY group_id ORDER BY count DESC", fetchall=True)
        tomorrow = date.today() + timedelta(days=1)
        failures = 0
        for group in groups:
            group = mysql.query("SELECT * FROM `groups` WHERE id = %s", (group['id'], ))
            subscribers = mysql.query("SELECT * FROM `group_subs` g LEFT JOIN `notifies` n ON g.user_id = n.user AND date = CURDATE() WHERE `group_id` = %s AND `subscribe` = 1 AND date IS NULL", (group['id'], ), fetchall=True)
            if(subscribers is None or subscribers == ()):
                continue
            lessons = mysql.query("SELECT * FROM `lessons` WHERE `date` = %s AND `group_id` = %s", (tomorrow.isoformat(), group['id']), fetchall=True)
            if(lessons is None or lessons == ()):
                continue
            for l in range(len(lessons)):
                lessons[l].update({"time_start": datetime.strptime(f"{lessons[l]['date']} {lessons[l]['time_start']}", "%Y-%m-%d %H:%M:%S"),
                    "time_end": datetime.strptime(f"{lessons[l]['date']} {lessons[l]['time_end']}", "%Y-%m-%d %H:%M:%S")})
            weather = mysql.query("SELECT `date`, `temp`, `weather` FROM `weather` WHERE `date` BETWEEN %s AND %s",
                (f"{lessons[0]['date']} {lessons[0]['time_start'].strftime('%H:%M')}", f"{lessons[-1]['date']} {lessons[-1]['time_end'].strftime('%H:%M')}"))
            if(weather == None):
                weather = mysql.query("SELECT `date`, `temp`, `weather` FROM `weather` WHERE date = (SELECT MAX(date) AS date FROM `weather` WHERE date < %s LIMIT 1)", (lessons[0]['time_start'].strftime("%Y-%m-%d %H:%M:%S"), ))
            if(weather == None or weather['date'].strftime("%Y-%m-%d") != lessons[0]['time_start'].strftime("%Y-%m-%d")):
                weather = {"temp": None, "weather": "Нет данных"}
            les = "\n".join([f"[{i['lesson_num']}] {i['name']} {i['type']}" for i in lessons])
            msg = f"""🔔 <u>Напоминание о расписании на завтра для <b>{group['name']}</b></u>:
<b>Кол-во пар</b>: {len(lessons)}
<b>Начало занятий</b>: {lessons[0]['time_start'].strftime("%H:%M")}
<b>Конец занятий</b>: {lessons[-1]['time_end'].strftime("%H:%M")}
<b>Погода</b>: {weather['weather']} {weather['temp']}°C
<b>Пары</b>:
<i>{les}</i>"""
            keyb = Tg.generateInlineKeyb(Tg.makeRows(Tg.makeButton("🗒️ Подробнее", f"date_rasp/{group['id']},{lessons[0]['date']}"),
                Tg.makeButton("🌐 Расписание на неделю", web_app={"url": f"https://ssturasp.l27001.net/group/{group['sstu_id']}"}),
                Tg.makeButton("❗ Отписаться от рассылки", f"toggle_sub/{group['id']}"), max_=2))
            for sub in subscribers:
                try:
                    res = Tg.sendMessage(sub['user_id'], msg, reply_markup=keyb, request_timeout=(5, 30))
                except requests.RequestException as exc:
                    # Request URLs can contain the bot token; log only the exception type.
                    logger.error("Notification request failed: %s", type(exc).__name__)
                    failures += 1
                    continue
                if res.get("ok"):
                    mysql.query("INSERT INTO notifies (`user`, `date`) VALUES (%s, CURDATE())", (sub['user_id'], ))
                elif res.get("error_code") == 403:
                    mysql.query("UPDATE `group_subs` SET `subscribe` = 0 WHERE `user_id` = %s", (sub['user_id'], ))
                else:
                    logger.error("Telegram rejected notification: %s %s", res.get("error_code"), res.get("description"))
                    failures += 1
                sleep(0.04)
        if failures:
            raise RuntimeError(f"{failures} notification attempts failed")
    finally:
        mysql.close()

def main(argv=None):
    parser = argparse.ArgumentParser(description="SSTU schedule parser")
    parser.add_argument('--debug', action='store_true', help="enable detailed logs and tracebacks")
    parser.add_argument('command', nargs='?', choices=('weather', 'groups', 'group', 'notify'))
    parser.add_argument('group_id', nargs='?', type=int, metavar='ID')
    args = parser.parse_args(argv)
    if(args.command == 'group' and args.group_id is None):
        parser.error("group requires ID")
    if(args.command != 'group' and args.group_id is not None):
        parser.error("ID is only supported for group")

    configure_logging(args.debug)
    try:
        logger.debug("Starting parser: %s", args.command or 'all groups')
        if(args.command is None):
            groups = parse_groups()
            with Pool(initializer=configure_logging, initargs=(args.debug,)) as p:
                p.map(parse_rasp, groups)
        elif(args.command == 'weather'):
            parse_weather()
        elif(args.command == 'groups'):
            parse_groups()
        elif(args.command == 'group'):
            parse_rasp(args.group_id)
        elif(args.command == 'notify'):
            notify_tomorrow()
        logger.debug("Parser finished")
    except Exception as e:
        logger.error("Parser failed: %s", e, exc_info=args.debug)
        return 1
    return 0

if(__name__ == "__main__"):
    raise SystemExit(main())
