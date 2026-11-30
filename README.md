# Compas — быстрый запуск для жюри

Инструкция для Windows и PowerShell. За несколько шагов вы загрузите демонстрационные данные, создадите администратора и аккаунты сотрудников разных ролей.

## 1. Скачать проект

```powershell
git clone https://github.com/nurd3v/Passport-KPC.git
cd Passport-KPC
```

Либо скачайте ZIP с GitHub, распакуйте его и откройте PowerShell в папке `Passport-KPC`.

## 2. Установить проект

Нужен Python 3.11 или новее. Выполните команды в PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Если активация окружения заблокирована, выполните и повторите активацию:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

## 3. Загрузить пример стада

```powershell
python -m app.importer data\dataset.xlsx
```

Дождитесь завершения импорта. Его нужно выполнить один раз на чистой базе.

## 4. Создать администратора

```powershell
python -m app.bootstrap_admin
```

Введите логин и пароль, когда программа попросит. Пароль администратора — не менее 12 символов. Сохраните их: они понадобятся для входа на сайт.

## 5. Создать аккаунты сотрудников через PowerShell

Запустите команду отдельно для каждого сотрудника:

```powershell
python -m app.create_staff
```

Программа спросит номер роли, логин, имя и пароль. Пароль вводится скрыто, его нужно подтвердить.

| Номер | Роль |
|---:|---|
| 1 | Зоотехник |
| 2 | Ветврач |
| 3 | Оператор |
| 4 | Руководитель |

Повторите команду для каждой нужной роли. Логин: 3–40 символов, латинские буквы, цифры, точка, дефис или `_`. Пароль: не менее 10 символов. Передайте сотрудникам их логин и пароль.

## 6. Запустить сайт

```powershell
$env:SECRET_KEY = [guid]::NewGuid().ToString() + [guid]::NewGuid().ToString()
$env:SECRET_KEY
python -m uvicorn app.main:app --reload
```

Сохраните показанное значение `SECRET_KEY`, чтобы использовать его при следующих запусках. Откройте <http://127.0.0.1:8000> и войдите под администратором или созданной ролью.

Остановить сервер: `Ctrl+C` в окне PowerShell.


