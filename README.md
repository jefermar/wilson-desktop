# Wilson

**Asistente personal con IA que cuida tu PC ASUS, portátil o de escritorio.** Vigila temperaturas, controla los ventiladores, enfría el equipo cuando hace falta y te ayuda con el resto del PC. Le hablas por chat o por voz desde el navegador.

![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6?style=flat-square&logo=windows&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688?style=flat-square&logo=fastapi&logoColor=white)
![ASUS](https://img.shields.io/badge/ASUS-TUF%20%2F%20ROG%20%2F%20PRIME-00539B?style=flat-square)

---

## Objetivo

Los portátiles gamer se calientan, y entender qué pasa exige mirar varias aplicaciones a la vez (Armoury Crate, el Administrador de tareas, monitores de sensores…).

Wilson junta todo en un solo lugar y lo vuelve **conversacional**:

- **Saber** en cualquier momento si el equipo se está sobrecalentando y por qué.
- **Actuar** al instante: subir ventiladores, limitar el procesador o cerrar lo que calienta.
- **Prevenir**: historial, avisos al celular, perfiles automáticos y aviso de mantenimiento cuando el equipo se calienta cada vez más.
- **Controlar el PC** con lenguaje natural: «¿por qué está lento?», «ventiladores al máximo», «apágalo en 30 minutos».

Está probado en un portátil **ASUS TUF Gaming A15 (FA506NF)** y en una placa de escritorio **ASUS PRIME H510M-E**. Corre sobre **Lyra**, un motor de agentes con IA en FastAPI (carpetas `orchestrator/`, `core/` y `api/`).

---

## Qué hace

### 🌡️ Temperaturas y diagnóstico
- Temperatura de CPU y GPU, carga, RAM, consumo de la GPU y batería en vivo.
- Estado general: **normal, tibio, caliente o crítico**, con recomendaciones concretas.
- Historial con gráfica (30 min, 2 h o 24 h) y resúmenes («¿cómo estuvo la última hora?»).
- Lista los programas que más CPU o RAM consumen y los cierra si tú lo confirmas.

### 🌀 Ventiladores (directo al firmware ASUS)
- Modos **Silencioso, Equilibrado y Turbo**. Wilson detecta el equipo y usa lo que tenga:

  | Equipo | Cómo cambia el modo | ¿Admin? |
  |---|---|---|
  | Portátil ASUS TUF / ROG | Modo térmico del firmware, como Fn+F5 o Armoury Crate (driver `ATKACPI`) | No |
  | PC de escritorio con [LibreHardwareMonitor](#3b-ventiladores-de-un-pc-de-escritorio-librehardwaremonitor) (cualquier marca de placa) | **En vivo**: Equilibrado devuelve el control a la curva de la BIOS; Silencioso y Turbo usan curvas de Wilson (temperatura → %) cada 3 s. También cambia el modo de energía de Windows | No (LHM sí, con su tarea programada) |
  | Placa ASUS de escritorio sin LHM | Guarda el perfil **Q-Fan** en la BIOS, pero **la placa lo aplica al reiniciar**. En vivo solo cambia el modo de energía de Windows | Sí, Wilson lo pide al arrancar |
  | Cualquier otro PC | Modo de energía de Windows (eficiencia / equilibrado / rendimiento) | No |

- **Velocidad mínima personalizada** («ventilador al 70%»): nunca baja de la curva de fábrica (portátil) o de la curva de seguridad de Wilson (escritorio: 70 % a 78 °C, 100 % a 85 °C), así que es segura.
- RPM reales (en portátiles por el firmware; en escritorio, por LibreHardwareMonitor).
- Botón **Enfriar**: Turbo + CPU al 99% (apaga el turbo boost, lo que baja varios grados).

### 🔋 Equipo
- Salud de la batería (capacidad actual frente a la original) y **tope de carga** (60 / 80 / 100 %).
- Brillo y **color RGB** de la luz del teclado.
- **GPU Eco**: apaga la tarjeta NVIDIA para ahorrar batería, y límite de potencia del procesador en vatios.
- **Perfiles automáticos**: juego → Turbo · batería → Silencioso + CPU 80 % · noche → Silencioso.

### 🖥️ Control del PC
- Volumen, música (play, pausa, siguiente), brillo, apagar pantalla, bloquear.
- Suspender y apagado programado, siempre con confirmación.
- Internet: velocidad, ping y qué programas tienen más conexiones.
- Discos (espacio y salud), limpieza de temporales y programas que arrancan con Windows.
- Informe de mantenimiento: avisa si la temperatura en reposo sube semana a semana (polvo, pasta térmica).

### 🔔 Avisos y voz
- Notificación de Windows y, opcionalmente, **Telegram** o WhatsApp cuando el PC se calienta.
- Ícono junto al reloj que cambia de color según la temperatura, con menú rápido.
- Voz: dictado con el micrófono, respuestas habladas y modo **«Oye Wilson»** (escucha continua).
- **Optimizador** (`/wilson/optimizer`): limpieza, mantenimientos programados y copia de seguridad de drivers.
- Además conserva lo del asistente base: memoria, tareas, Google Calendar, clima, noticias, divisas y YouTube.

---

## Requisitos: qué descargar

| Qué | Para qué | Dónde |
|---|---|---|
| **Windows 10 u 11** | Wilson usa APIs de Windows (energía, audio, registro, notificaciones) | — |
| **Portátil ASUS TUF o ROG** con *ASUS System Control Interface* | Control de ventiladores, batería y teclado. Viene con MyASUS o Armoury Crate | [MyASUS](https://www.asus.com/supportonly/myasus/) / [Armoury Crate](https://rog.asus.com/armoury-crate/) |
| *o* **placa base ASUS de escritorio** | Perfiles Q-Fan de los ventiladores. No hace falta instalar nada: la interfaz viene en la BIOS | — |
| **Python 3.12 o superior** (probado con 3.14) | Ejecutar Wilson. Marca *Add Python to PATH* al instalar | [python.org](https://www.python.org/downloads/) |
| **XAMPP** (MySQL / MariaDB) | Guardar conversaciones | [apachefriends.org](https://www.apachefriends.org/) |
| **Clave de Groq** (gratis) | El cerebro de IA | [console.groq.com/keys](https://console.groq.com/keys) |
| **Git** | Clonar el repositorio | [git-scm.com](https://git-scm.com/downloads) |
| **Chrome o Edge** | La interfaz y el modo «Oye Wilson» | — |
| Driver de NVIDIA *(si tienes GPU NVIDIA)* | Temperatura y uso de la GPU (`nvidia-smi`) | [nvidia.com](https://www.nvidia.com/Download/index.aspx) |

**Opcionales:**

| Qué | Para qué |
|---|---|
| [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) | Temperatura exacta del CPU (sin él se usa la zona térmica de Windows, que puede estar muy lejos de la real) y, en PCs de escritorio, **mover los ventiladores en vivo**. Ver [paso 3b](#3b-ventiladores-de-un-pc-de-escritorio-librehardwaremonitor) |
| Bot de Telegram | Recibir los avisos en el celular |
| Credenciales de Google Cloud | Agenda de Google Calendar |

> **Permisos de administrador:** Wilson no los necesita. En portátiles los ventiladores van por el driver `ATKACPI` de ASUS, el mismo canal que usa [G-Helper](https://github.com/seerge/g-helper). En escritorio el que corre como administrador es LibreHardwareMonitor (con su tarea programada, sin aviso). Solo si una placa ASUS no tiene LHM, Wilson pide administrador al arrancar para guardar el perfil Q-Fan.

---

## Instalación (primera vez)

### 1. Clonar

```powershell
git clone https://github.com/jefermar/wilson-desktop.git wilson
cd wilson
```

### 2. Entorno de Python y dependencias

```powershell
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Base de datos

1. Abre **XAMPP** y enciende **MySQL**.
2. Aplica las migraciones en orden. La primera crea la base `lyra_db`:

```powershell
foreach ($f in Get-ChildItem migrations\*.sql | Sort-Object Name) {
  Get-Content $f.FullName -Raw | C:\xampp\mysql\bin\mysql.exe -u root
}
```

> Aplícalas **una sola vez**: la `005` agrega columnas y fallaría si se repite.

### 3b. Ventiladores de un PC de escritorio (LibreHardwareMonitor)

Solo si **no** es un portátil ASUS. Las placas de escritorio no dejan mover los ventiladores en vivo desde Windows: la interfaz de ASUS solo guarda el perfil Q-Fan para el próximo arranque. LibreHardwareMonitor (LHM) escribe la velocidad directamente en el chip de la placa con su driver PawnIO, y Wilson le da las órdenes.

1. Instálalo: `winget install LibreHardwareMonitor.LibreHardwareMonitor`
2. Ábrelo una vez como administrador. Si pregunta por PawnIO, acepta instalarlo.
3. En **Options → Remote Web Server**, marca **Run** y, en **Interface / Port**, elige `127.0.0.1` y el puerto `8085`, para que no quede abierto a la red.
4. En **Options**, marca **Start Minimized** y **Run On Windows Startup**. Esto crea la tarea programada `LibreHardwareMonitor`, que lo abre como administrador al iniciar sesión sin aviso de Windows.

Wilson lanza esa tarea si al arrancar no encuentra LHM, y en el panel aparecen las RPM reales.

### 4. Configuración

```powershell
copy .env.example .env
notepad .env
```

Como mínimo pon tu `GROQ_API_KEY`. Si tu MySQL tiene contraseña, también `DB_PASS`. El resto es opcional (ver [Configuración](#configuración)).

### 5. Encender

Doble clic en **`start_wilson.bat`**. En unos segundos se abre http://127.0.0.1:8100/wilson.

---

## Uso diario

### Encender y apagar

- **Encender:** doble clic en `start_wilson.bat`. Wilson corre en segundo plano, sin ventana, y aparece su **ícono junto al reloj**. Si ya estaba encendido, el `.bat` solo abre la página.
- **Apagar:** clic derecho en el ícono → **Salir de Wilson**. Si no lo ves, está en la flechita **^** de iconos ocultos.
- **Logs:** `logs/wilson_console.log`.

Si quieres ver los mensajes en vivo mientras depuras:

```powershell
venv\Scripts\python.exe main.py
```

No hagas clic dentro de esa terminal: Windows pausa el programa mientras haya texto seleccionado.

### La página

| Sección | Qué tiene |
|---|---|
| **Resumen** | Veredicto («Tu PC está caliente»), cifras clave, alertas y botones Enfriar / Normal |
| **Procesador y Gráfica** | Medidores de temperatura, carga, límite del CPU y consumo |
| **Ventiladores** | RPM en vivo, modo y velocidad mínima (Auto / % / Máximo) |
| **Temperaturas** | Gráfica de 30 min, 2 h o 24 h con promedio y máximo |
| **Sistema** | Batería y tope de carga, perfiles automáticos, avisos, volumen, brillo, música, teclado y discos |
| **Chat** | Texto, micrófono (barra espaciadora) y «Oye Wilson». En el celular se abre con el botón flotante |

### Cosas que le puedes decir

| Tema | Ejemplos |
|---|---|
| Temperatura | «¿se está calentando?» · «resumen de la última hora» · «¿cómo estuvo hoy?» |
| Enfriar | «enfríalo» · «ventiladores al máximo» · «ventilador al 70%» · «modo silencioso» · «vuelve a lo normal» |
| Procesos | «¿qué consume más?» · «¿por qué está lento?» · «cierra Chrome» |
| Batería | «¿cómo está la batería?» · «pon el tope de carga en 80» |
| Perfiles | «activa los perfiles automáticos» · «la noche empieza a las 23» |
| Salud | «informe de mantenimiento» · «¿cómo están los discos?» · «limpia los temporales» |
| Inicio de Windows | «¿qué programas arrancan con Windows?» · «desactiva Discord al iniciar» |
| Control | «sube el volumen» · «pausa la música» · «brillo al 30» · «apaga la pantalla» · «bloquea el PC» |
| Energía | «suspende el PC» · «apágalo en 30 minutos» · «cancela el apagado» |
| Internet | «¿cómo está el internet?» · «¿cuál es mi ping?» |

Todo lo que borra, cierra o apaga **pide confirmación** («sí» / «cancela»).

### Perfiles automáticos

| Situación | Ventiladores | CPU |
|---|---|---|
| Juego abierto, o GPU por encima del 70 % durante 1 minuto | Turbo | 100 % |
| Con batería | Silencioso | 80 % |
| De noche (22:00 a 07:00 por defecto) | Silencioso | 100 % |
| Resto del tiempo | Equilibrado | 100 % |

Si cambias el modo a mano, los perfiles se pausan 30 minutos.

### Avisos por Telegram

1. En Telegram, habla con **@BotFather**, crea un bot con `/newbot` y copia el token.
2. Escríbele cualquier cosa a tu bot y abre `https://api.telegram.org/bot<TOKEN>/getUpdates`. Copia el número de `"chat":{"id": ...}`.
3. Ponlos en `.env` como `WILSON_TELEGRAM_TOKEN` y `WILSON_TELEGRAM_CHAT_ID`.
4. Reinicia Wilson y dile «manda un aviso de prueba».

---

## Cómo funciona

```
 Navegador (/wilson) ── chat, voz y panel
        │
        ▼
 FastAPI (main.py)
   ├─ /chat ───────► Orquestador Lyra ──► LLM (Groq)
   │                   │  · antes de llamar al LLM lee los sensores y le pasa
   │                   │    los datos reales, para que no invente cifras
   │                   │  · solo le envía las herramientas relevantes al mensaje
   │                   ▼
   │                 tools/wilson.py (≈50 herramientas)
   │                   ▼
   ├─ /wilson/* ───► services/
   │                   ├─ asus_atk.py    portátil ASUS (ATKACPI): modos, curvas, batería, teclado
   │                   ├─ fan_control.py escritorio: curvas en vivo a través de LibreHardwareMonitor
   │                   ├─ asus_board.py  placa ASUS sin LHM (WMI ASUSManagement): perfil Q-Fan al reiniciar
   │                   ├─ power_mode.py  modo de energía de Windows (cualquier PC)
   │                   ├─ hardware.py    sensores, elige la vía de control, límite de CPU, diagnóstico
   │                   ├─ pc_control.py  audio, pantalla, energía, red, discos, inicio
   │                   ├─ notify.py      Windows, Telegram, WhatsApp
   │                   └─ tray.py        ícono junto al reloj
   │
   └─ Monitor (cada 30 s): historial, alertas y perfiles automáticos
```

### De dónde salen los datos

| Dato | Fuente |
|---|---|
| Temperatura del CPU | Zona térmica ACPI de Windows (aproximada) o LibreHardwareMonitor (exacta) |
| Temperatura, uso y consumo de la GPU | `nvidia-smi` |
| RPM, modo, curvas, batería y teclado (portátil) | Driver `ATKACPI` de ASUS (`DeviceIoControl`, métodos DSTS / DEVS) |
| Perfil y curva de ventiladores (escritorio) | WMI `root/wmi:ASUSManagement` de la BIOS (`GetFanPolicy` / `SetFanPolicy`, `Get/SetManualFanCurve`) |
| Modo de energía | `powrprof.dll` (`PowerSetActiveOverlayScheme`) |
| Carga, RAM, procesos y batería | `psutil` |
| Límite del CPU | `powercfg` (estado máximo del procesador) |

### Niveles de temperatura

| Nivel | CPU | GPU |
|---|---|---|
| Normal | menos de 75 °C | menos de 75 °C |
| Tibio | 75 °C o más | 75 °C o más |
| Caliente | 85 °C o más | 83 °C o más |
| Crítico | 92 °C o más | 87 °C o más |

Se ajustan en `CPU_LIMITS` y `GPU_LIMITS` de [`services/hardware.py`](services/hardware.py).

### Datos locales

Todo queda en tu PC:
- **`data/cami.db`** (SQLite): historial de 7 días, resumen diario de 1 año, alertas, ajustes, memoria y tareas.
- **MySQL:** las conversaciones.

Ninguno de los dos se sube a git.

---

## Configuración

Todo vive en **`.env`**; la plantilla completa está en [`.env.example`](.env.example).

| Variable | Para qué | Por defecto |
|---|---|---|
| `GROQ_API_KEY` | Clave del modelo de IA (**obligatoria**) | — |
| `LLM_PROVIDER` / `OPENAI_MODEL` | Proveedor y modelo | `groq` / `openai/gpt-oss-120b` |
| `LLM_FALLBACK_MODELS` | Modelos de respaldo si se acaba el cupo gratis | — |
| `DB_HOST`, `DB_USER`, `DB_PASS`, `DB_NAME` | MySQL | `localhost`, `root`, vacío, `lyra_db` |
| `PORT` | Puerto web | `8100` |
| `WILSON_MONITOR_SEC` | Segundos entre lecturas | `30` |
| `WILSON_AUTO_COOL` | `true` = enfría solo si pasa 1 minuto en crítico | `false` |
| `WILSON_TRAY` | Ícono junto al reloj | `true` |
| `WILSON_ELEVATE` | Placa ASUS sin LibreHardwareMonitor: pedir administrador al arrancar para guardar el perfil Q-Fan | `true` |
| `WILSON_LHM_TASK` | Tarea programada que abre LibreHardwareMonitor si no está corriendo | `LibreHardwareMonitor` |
| `WILSON_TELEGRAM_TOKEN` / `WILSON_TELEGRAM_CHAT_ID` | Avisos por Telegram | — |
| `WILSON_ALERT_COOLDOWN_MIN` | Minutos mínimos entre avisos | `15` |
| `WILSON_LHM_URL` | Servidor web de LibreHardwareMonitor (sensores y control de ventiladores) | `http://127.0.0.1:8085/data.json` |
| `CAMI_DEFAULT_CITY` / `CAMI_TIMEZONE` | Ciudad para el clima y zona horaria | `Popayán` / `America/Bogota` |

Después de cambiar el `.env`, reinicia Wilson.

---

## Estructura del proyecto

| Ruta | Qué contiene |
|---|---|
| [`start_wilson.bat`](start_wilson.bat) | Lanzador: crea el venv si falta y arranca en segundo plano |
| [`wilson_service.pyw`](wilson_service.pyw) | Arranque sin ventana; pide administrador si la placa lo necesita |
| [`main.py`](main.py) | Servidor FastAPI, monitor e ícono |
| [`services/asus_atk.py`](services/asus_atk.py) | Canal directo al firmware de portátiles ASUS |
| [`services/fan_control.py`](services/fan_control.py) | Curvas de ventilador en vivo vía LibreHardwareMonitor |
| [`services/asus_board.py`](services/asus_board.py) | Q-Fan de placas ASUS de escritorio (se aplica al reiniciar) |
| [`services/power_mode.py`](services/power_mode.py) | Modo de energía de Windows |
| [`services/hardware.py`](services/hardware.py) | Sensores, modos, límite de CPU y diagnóstico |
| [`services/pc_control.py`](services/pc_control.py) | Audio, pantalla, energía, red, discos, temporales y programas de inicio |
| [`services/notify.py`](services/notify.py) · [`services/tray.py`](services/tray.py) | Avisos e ícono |
| [`tools/wilson.py`](tools/wilson.py) | Herramientas de la IA, monitor, historial y perfiles |
| [`projects/wilson.yaml`](projects/wilson.yaml) · [`projects/personalities_wilson.yaml`](projects/personalities_wilson.yaml) | Reglas, personalidad y voz |
| [`api/routers/wilson.py`](api/routers/wilson.py) | Endpoints `/wilson/*` |
| [`static/wilson/index.html`](static/wilson/index.html) | La interfaz web |
| [`migrations/`](migrations/) | Esquema de la base de datos |
| `orchestrator/`, `core/`, `api/` | Motor Lyra (orquestador, LLM, voz) |

### API rápida

```bash
curl http://127.0.0.1:8100/wilson/hw                    # estado térmico (JSON)
curl http://127.0.0.1:8100/wilson/hw/history?minutes=60 # historial
curl http://127.0.0.1:8100/wilson/system                # batería, audio, discos, perfiles
curl -X POST http://127.0.0.1:8100/wilson/hw/mode -H "Content-Type: application/json" -d "{\"action\":\"cool\"}"
#   action: cool | normal | silencioso | equilibrado | turbo
```

---

## Compatibilidad y límites

- **Probado en:** ASUS TUF Gaming A15 FA506NF (2023) y placa ASUS PRIME H510M-E, Windows 11, Python 3.14.
- **Otros ASUS TUF / ROG:** deberían funcionar si tienen *ASUS System Control Interface*. Los IDs de dispositivo son los mismos que usa G-Helper. Wilson detecta al arrancar qué funciones tiene cada modelo y apaga las que faltan.
- **Antes de usarlo en otro modelo**, sigue [`docs/probar-otro-tuf.md`](docs/probar-otro-tuf.md): son comandos de copiar y pegar que dicen qué funciones soporta tu equipo.
- **ASUS TUF F15 FX507ZC4 (Intel):** revisado con ese script. Funcionan sensores, modos, GPU Eco, teclado y batería. Límite de CPU en Intel: máximo 45 W.
- **PCs de escritorio:** con LibreHardwareMonitor, los ventiladores de cualquier placa que LHM soporte (Nuvoton, ITE, Fintek…). No tienen tope de batería ni luz de teclado. Los conectores a 0 RPM al detectarlos no se tocan.
- **Q-Fan sin LHM (placas ASUS):** `SetFanPolicy` solo guarda el perfil en la BIOS; probado en la PRIME H510M-E: los ventiladores no cambian hasta reiniciar.
- **Otras marcas sin LHM:** temperaturas, procesos, límite de CPU y control del PC funcionan; los modos cambian solo el modo de energía de Windows.
- **Modo de energía de Windows:** solo surte efecto con el plan de energía *Equilibrado*.
- **Temperatura del CPU:** sin LibreHardwareMonitor sale de la zona térmica ACPI, que en algunas placas no es la del CPU (en la H510M-E marcaba 28 °C con el CPU a 68 °C).

---

## Problemas comunes

| Problema | Solución |
|---|---|
| No abre la página y no aparece el ícono | Revisa el final de `logs/wilson_console.log` |
| «Control limitado» en un portátil | No se pudo abrir `ATKACPI`. Instala o actualiza *ASUS System Control Interface* (MyASUS / Armoury Crate). Mientras tanto, usa Fn+F5 |
| «Control limitado» en un PC de escritorio | LibreHardwareMonitor no está abierto o no tiene el Remote Web Server activo (prueba http://127.0.0.1:8085). Ver [paso 3b](#3b-ventiladores-de-un-pc-de-escritorio-librehardwaremonitor) |
| Cambio el modo y los ventiladores no cambian (escritorio) | Sin LibreHardwareMonitor la placa solo guarda el perfil Q-Fan para el próximo arranque. Instala LHM |
| Armoury Crate cambia el modo de vuelta | A veces reaplica su modo. Elígelo de nuevo en Wilson o cierra Armoury Crate |
| Error de base de datos al chatear | Enciende MySQL en XAMPP y revisa que aplicaste las migraciones |
| La IA da error 401 | Revisa `GROQ_API_KEY` en `.env` |
| La IA da error 429 | Se acabó el cupo gratis por minuto: espera un poco o configura `LLM_FALLBACK_MODELS` |
| Puerto ocupado | Wilson ya está abierto (mira el ícono) o cambia `PORT` en `.env` |
| CPU muy caliente con poca carga | Activa LibreHardwareMonitor para confirmar. Si se confirma, toca limpiar los ventiladores y cambiar la pasta térmica |
| El micrófono o «Oye Wilson» no funcionan | Permite el micrófono para `127.0.0.1` en Chrome o Edge |

---

## Seguridad

- La IA **no ejecuta comandos, no cierra programas ni borra archivos por su cuenta**: solo los propone, y se ejecutan cuando respondes «sí».
- Cambiar el modo, la velocidad de ventiladores o el límite de CPU es reversible y se hace directo («Normal» lo deja todo como estaba).
- La velocidad personalizada de ventiladores nunca baja de la curva de fábrica.
- Wilson controla hardware real: **no lo expongas a internet**. Por defecto solo escucha en `127.0.0.1`. Si lo publicas, define `CAMI_ACCESS_TOKEN`.
- Las claves van solo en `.env`, que está en `.gitignore`.

---

## Créditos

- Motor **Lyra** / asistente **Cami**: base de orquestación, LLM y voz.
- IDs del firmware ASUS documentados por [G-Helper](https://github.com/seerge/g-helper) y el driver `asus-wmi` de Linux.
