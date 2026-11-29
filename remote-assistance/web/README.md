# JolufaSoft Remote · Control web

Panel en español para controlar un Android autorizado desde un navegador en la computadora o el TV Box. Muestra capturas actualizadas, acepta toques y deslizamientos y ofrece teclas Atrás, Inicio, Recientes, Activar pantalla y mando direccional. Pulsa **Usar mando en Android** para enviar las flechas y Aceptar al teléfono. **Atrás**, **Esc** o mantener pulsado **Aceptar** durante un segundo devuelve el mando al panel. El botón **Atrás** de la sección Navegación sigue enviando Atrás a Android.

## Primera prueba con un solo Android

Instala Android Platform-Tools en la computadora y confirma que el teléfono aparezca como `device` en `adb devices` por USB o por depuración inalámbrica. En un equipo con un solo Android autorizado puedes iniciar el panel sin el relay ni otro teléfono.

```bash
serial=$(adb devices | awk '$2=="device"{print $1; exit}')
test -n "$serial" && python3 server.py --adb-serial "$serial"
```

Abre `http://127.0.0.1:8787` e ingresa el código aleatorio que imprime la terminal. El APK de JolufaSoft Remote no interviene en esta prueba local. Comprueba la pantalla, Inicio, Atrás y un toque.

## Usar un teléfono asistido por el relay de JolufaSoft

Requiere Python 3.10 o posterior, ADB en el PATH, un teléfono registrado para recibir asistencia y una cuenta habilitada para darla. La primera conexión de este nuevo operador puede requerir autorizar su propia clave ADB en Android.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py --relay remoto.jolufasoft.com
```

El programa pide la contraseña del operador en la terminal. Puedes indicar `--operator usuario` y `--device nombre-o-id`. El navegador muestra los teléfonos autorizados con su estado. Elige uno y pulsa **Conectar**. El panel muestra la versión y la última señal cuando el relay las reporta. El cambio de teléfono cierra el túnel anterior y descarta los controles iniciados sobre la vista anterior. El panel reutiliza HTTPS, el túnel autenticado y el pin de huella SSH del relay. ADB se conecta a un puerto local asignado al seleccionar. Las pestañas de una misma ejecución comparten el teléfono activo. **Desconectar** libera el túnel y vuelve al selector. **Comprobar ADB** consulta el estado de ADB, la versión de Android y la batería si el equipo las devuelve. **Ver aplicaciones** muestra los paquetes de terceros o del sistema del perfil Android activo, con un buscador. El inventario web es de consulta.

## Acceso desde un TV Box

Ejecuta el puente en la computadora o en un equipo Linux accesible desde el TV Box. Puedes escuchar en la IPv4 concreta de la LAN con `--listen` y un certificado confiable para ese navegador mediante `--cert` y `--tls-key`. También puedes mantener el proceso en loopback detrás de un proxy HTTPS que preserve el encabezado Host. En ese caso indica el origen externo, sin barra final.

```bash
.venv/bin/python server.py --relay remoto.jolufasoft.com --public-origin https://panel.ejemplo.uy
```

Configura el proxy para entregar ese origen a `127.0.0.1:8787` dentro de la LAN o VPN. El navegador abre el origen HTTPS y usa el código de esa ejecución. El código y la cookie dejan de ser válidos al cerrar el proceso. El panel acepta controles de pantalla y teclas acotadas. Los puertos ADB quedan en loopback.

## Archivos y alcance

- `server.py` sirve el panel, gestiona el acceso y ejecuta controles ADB fijos.
- `static/` contiene la interfaz HTML, CSS y JavaScript.
- `requirements.txt` agrega las dependencias que requiere el transporte del relay. El modo ADB directo usa solo la biblioteca estándar de Python.
- Esta primera versión usa capturas PNG. Transmisión de video de alta frecuencia, sesiones múltiples, audio y transferencia de archivos se mantienen fuera de este panel.
