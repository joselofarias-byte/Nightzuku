# JolufaSoft Remote 0.9.14-beta

Iniciá sesión una vez para abrir el inventario de dispositivos. Una cuenta con ambos permisos puede controlar dispositivos y activar la asistencia en el propio equipo durante la misma sesión. Oracle · JolufaSoft se selecciona en una instalación nueva y Tailscale · Oracle A1 Hop también aparece en el selector. Las direcciones predeterminadas se pueden sustituir al compilar.

La versión 0.9.11 usa un inventario ampliado. Actualizá `relay-login.py` donde corre `jremote-login.service` y reiniciá el servicio. Las sesiones anteriores siguen listas para consultar dispositivos ya registrados. Volvé a ingresar con la cuenta administradora en los equipos que quieras registrar también para recibir asistencia, así el servidor puede asociar ambas funciones a una sola fila.

**Recordar mi sesión** conserva el acceso en este dispositivo. Si la opción queda desmarcada, el acceso y la disponibilidad duran mientras el proceso siga activo; la contraseña no se guarda. **Cerrar sesión** pide confirmación.

## Acceso HTTPS con Caddy

En una instalación existente, crea el registro DNS del dominio público y descarga juntos
`setup-https-relay.sh`, `relay-login.py` y `relay-wss.py`. Ejecuta
`sudo bash setup-https-relay.sh dominio IP-local /etc/caddy/Caddyfile` en el Oracle.
El instalador valida Caddy y conserva los otros sitios. La API y el túnel WebSocket comparten
HTTPS en el 443. El SSH del relay también escucha en bucle local y sus cuentas se autentican
con la llave privada de cada instalación. Los puertos internos de ADB y del relay no se publican.

Los servidores se agregan en Configuración de servidores. En Avisos entre teléfonos se configura el servidor principal y, opcionalmente, un respaldo.

El respaldo **Tailscale · Oracle A1 Hop** usa la ruta privada del mismo Oracle. Un VPS independiente se añade por dominio una vez que tiene su propio relay operativo y cuentas configuradas.

## Perfiles de asistencia

En **Este dispositivo → Perfil** se puede elegir **Personalizado**, **Niño**, **Adulto mayor** o **Persona vulnerable** y ajustar las casillas. El perfil se guarda en el teléfono y se incluye en el respaldo cifrado de Cuidado.

**Negar todo** desmarca asistencia remota, Avisos y Cuidado. Al guardar, se retira la autorización de asistencia, se detienen los servicios correspondientes y se pausa el seguimiento. **Autorizar todo** marca las tres casillas y vuelve a dejar esas funciones disponibles para configurar. El tamaño de los controles se ajusta aparte. La aceptación de asistencia y los permisos de Android se conceden en el mismo teléfono.

## Emparejamiento y cuentas por correo — diseño pendiente

- El ID fijo identifica al equipo; un código aleatorio de corta duración sirve para iniciar una solicitud. El teléfono asistido presenta el controlador, la modalidad y el alcance para aprobar localmente.
- Una sesión de un solo uso caduca. Un vínculo permanente queda asociado a la clave del controlador ya aprobado y puede revocarse. Puede requerir una contraseña adicional. El dispositivo asistido puede identificarse por su propia clave incluso si su usuario no abre una cuenta de correo.
- Antes de habilitar altas públicas, el relay debe aplicar la autorización por equipo tanto en el inventario como en la conexión. Hay que migrar accesos cruzados existentes a permisos explícitos.
- El correo verifica la titularidad mediante un código de un solo uso con vencimiento y límite de intentos. La autenticación de los controladores y la recuperación de la cuenta se diseñan por separado. Los respaldos remotos deben aislarse por cuenta y cifrarse; las autorizaciones de control se confirman otra vez al restaurar.

## Aceptación de asistencia remota

En el teléfono asistido, **Activar asistencia permanente** abre el aviso de alcance antes de conectar. Las dos declaraciones se marcan por separado. La aceptación se guarda en el teléfono para esa cuenta, servidor y versión del aviso. Los equipos que ya estaban disponibles deben aceptar la primera vez tras actualizar.

**Retirar autorización** cierra la asistencia de JolufaSoft Remote. Está en **Este dispositivo → Autorizaciones de asistencia** y en la notificación de asistencia activa. La asistencia pausada o retirada no vuelve a activarse por abrir una pantalla simplificada ni por reiniciar el teléfono. Avisos, Cuidado y los permisos generales de Android se pueden revisar desde el mismo diálogo.

## Avisos de teléfono en la misma cuenta

Los dos equipos deben entrar con la misma cuenta y usar un relay actualizado. En el equipo que publica, elegí las direcciones que querés compartir y aceptá los permisos de Android. En el otro activá **Recibir avisos emergentes**. Los avisos telefónicos de la cuenta no requieren el código de Cuidado. El canal usa la sesión autenticada y una clave de cifrado administrada por el relay. El acceso queda limitado a esa cuenta.

Los SMS enviados notifican el destinatario, sin leer el texto ni reenviar el historial. La función depende de que Android permita el permiso de lectura, y cubre SMS del proveedor de telefonía. No abarca RCS ni mensajería de otras aplicaciones. Las llamadas salientes se pueden filtrar independientemente de las entrantes.

## Oracle

Desde una copia de este directorio, ejecuta:

```bash
sudo bash setup-tailnet-login.sh
```

El Oracle necesita OpenSSH, Python 3 y Tailscale con HTTPS habilitado. Limita TCP 8443 y 2223 en la política del tailnet a los teléfonos que usan la app. El instalador muestra las dos contraseñas generadas y el nombre del servidor. El servicio HTTPS de Tailscale Serve queda en 8443 y el SSH dedicado, en 2223. La API asigna un puerto de reenvío a cada teléfono y lo mantiene en bucle local. El instalador deja el SSH administrativo del Oracle y el servicio de la versión 1.1 en sus puertos anteriores.

## Cuentas y roles

La cuenta inicial `remote-operator-01` administra las cuentas desde **Menú ⋮ → Administrar cuentas**. Desde **Menú ⋮ → Agregar usuario**, el administrador puede crear cuentas para dar asistencia, recibirla o hacer ambas cosas. También puede cambiar contraseñas y desactivar cuentas. La cuenta administradora obtiene ambos permisos al iniciar sesión con la versión actual y el relay actualizado.

Al cambiar una contraseña o desactivar una cuenta se revocan sus credenciales para conexiones nuevas. Un túnel SSH ya establecido puede seguir abierto hasta que termine su conexión. Los teléfonos afectados deben volver a iniciar sesión para registrar su llave.

En una instalación existente, actualiza `/etc/jremote-login/relay-login.py` y reinicia solo `jremote-login.service`. La API migra las dos cuentas iniciales y los equipos registrados durante el arranque.

## Nombres visibles, avatares y bloqueo local

El inicio muestra tarjetas de dispositivos. La administración de cuentas usa un selector. El administrador puede editar el nombre visible de una cuenta o de un teléfono. Las cuentas mantienen su usuario de acceso y un nombre de teléfono elegido por el administrador se conserva al volver a registrar el mismo dispositivo con la misma cuenta.

Toca el avatar junto al menú para elegir gato, robot, zorro o planeta. El avatar se guarda localmente. En **Administrar cuentas → Opciones de la cuenta → Elegir avatar** puedes asignar una imagen a cada usuario de la lista. El encabezado muestra la versión instalada.

En cada teléfono, **Menú ⋮ → Bloqueo de la aplicación** permite configurar un PIN local, una contraseña local o el desbloqueo de Android (biometría fuerte o credencial del dispositivo, en Android 11 o posterior). Se solicita al volver con la aplicación en segundo plano y al volver a abrirla. **Bloquear ahora** permite hacerlo de inmediato. El bloqueo protege la interfaz del teléfono y la asistencia en segundo plano sigue disponible. Una vez desbloqueada la aplicación, puedes capturar el diagnóstico y los errores.

## Teléfonos

En la misma Wi-Fi, abrí **Dispositivos ADB → Vincular dispositivo**. En el otro Android, abrí la opción de vincular con código de la depuración inalámbrica. Elegí el equipo detectado e ingresá su código. La app descubre ambos puertos y guarda el equipo tras comprobar la conexión. **Ingresar dirección manualmente** queda disponible como alternativa.

- **Recibir asistencia.** Configurá ADB una vez en el propio equipo y activá **Recibir asistencia** desde la tarjeta **Este dispositivo**. La notificación indica la disponibilidad. Podés detenerla desde esa misma tarjeta.
- **Dar asistencia.** Abrí la tarjeta de un equipo habilitado para recibir y pulsá **Conectar**. Si Android pide autorización ADB, aceptala en el equipo asistido. Los controladores sin permiso para recibir aparecen como informativos, y el catálogo conserva el último estado conocido de los teléfonos asistidos.

La ayuda breve sobre el uso y los servidores se abre desde **Menú ⋮ → Ayuda**.

## Estado de la beta

El código Android compiló y pasó las pruebas unitarias. La interfaz de configuración de ADB se verificó en el emulador. Las pruebas del panel web se ejecutaron en Chromium con dispositivos simulados. Las funciones que dependen de permisos, red local o del relay necesitan también una prueba en dispositivos físicos.

| Área | Implementado en el código | Falta para cerrar |
| --- | --- | --- |
| ADB local y asistencia | Descubrimiento mDNS portado de Nightzuku, vinculación por código Android, comprobación de autenticación y reintentos del túnel. Inicio completo, simple o por notificación, con bloqueo local. | Validar en el HONOR 200 la primera vinculación, el reinicio, los cambios de red y la recuperación con la depuración disponible. |
| Cuentas y pantalla inicial | Inicio de sesión único, modos según permisos de la cuenta, servidores configurables, versión visible, normalización de usuario, confirmación y fortaleza de contraseña, bloqueo local con PIN, contraseña o biometría. | Probar la sesión con ambos roles, la huella y la reanudación en una instalación real. |
| Web y TV Box | Selector de teléfonos, última señal y versión, control de pantalla, teclado y mando, diagnóstico ADB y consulta de paquetes de terceros y de sistema del perfil activo. | Prueba física con el mando del TV Box y validación del flujo desde un solo teléfono en el laboratorio real. |
| Administración Android | Detener, congelar, descongelar, suspender y reanudar apps de terceros. Desinstalación con confirmación de Android. Diagnóstico de red, reinicio de asistencia y restricción de instalaciones con propietario de dispositivo o perfil. | Bloqueo por contraseña de cada app. Las apps de sistema se pueden consultar. |
| Cuidado y avisos | Alertas de SMS y llamadas con filtros, ubicación y geocercas con MapLibre, apertura de apps seleccionadas, aviso por SMS si falla Internet, mensaje emergente, alarma, historial acotado y respaldo cifrado. | Pruebas con permisos reales, cambio de red, modo silencio y restauración. |
| Voz y redundancia | Pulsar para hablar con clips cifrados de hasta tres segundos. Servidores secundarios configurables para avisos. | Audio bidireccional en vivo y conmutación automática del túnel de control entre VPS. |
| Actualización | El controlador verifica el paquete y el certificado del APK antes de transferirlo. El cliente incluye comprobaciones de versión y firma. | Instalar por primera vez con el certificado nuevo y verificar una actualización posterior sobre esa instalación. |

[Compilación y pruebas Android](https://github.com/joselofarias-byte/Nightzuku/actions/runs/46263316035) · [Capturas de la beta](https://github.com/joselofarias-byte/Nightzuku/actions/runs/46263316116)

## Certificado a partir de la 0.9.8-beta

La huella SHA-256 de la firma nueva es `2543ca33493683c767852a2bd82f5dd9a53a4950ec5eed2b4727da080faaefa4`. Se usa el mismo identificador de paquete `com.jolufasoft.remote`. Una instalación con la firma anterior requiere respaldo y reinstalación para pasar a este certificado. Las actualizaciones firmadas con la misma clave nueva conservan la identidad de la instalación.

## Compilación

`bash build-android.sh` compila la variante de publicación y exige las variables `SCRCPY_KEYSTORE`, `SCRCPY_KEYSTORE_PASSWORD`, `SCRCPY_KEY_ALIAS` y `SCRCPY_KEY_PASSWORD`. Usa JDK 17, Android SDK 36 y Build Tools 36.0.0. Antes de compilar, `verify-release-signature.sh --keystore` comprueba la huella del alias y verifica que su clave privada se puede usar. Luego se verifica otra vez el certificado en el APK de salida. El workflow publica el artefacto `jremote-release` solo con ese control.

`bash build-android.sh local` compila explícitamente para pruebas y deja el resultado en `dist/local`.

Para preconfigurar un dominio principal distinto antes de compilar, define `ORG_GRADLE_PROJECT_jremoteDefaultServer` o `ORG_GRADLE_PROJECT_jremoteTailnetServer` con el nombre completo.

## Control web desde computadora o TV Box

El [panel web](web/README.md) permite seleccionar un teléfono autorizado, ver y controlar su pantalla, comprobar ADB y cerrar el túnel desde el navegador. En el TV Box, activa **Usar mando en Android**. Atrás, Esc o mantener Aceptar un segundo vuelve al panel.

## Inicio de sesión y modos de asistencia

Desde el inicio puedes abrir Dispositivos ADB o configurar ADB en el propio teléfono. Para gestionar un equipo con dirección conocida, utiliza la opción manual de Dispositivos ADB. Inicia sesión una vez. Si tu cuenta tiene permiso para ambos modos, puedes cambiar entre dar y recibir asistencia desde el inicio. Al pasar a Dar asistencia se desactiva la disponibilidad de este teléfono.

El administrador puede asignar ambos modos al crear una cuenta o habilitarlos para una cuenta existente desde sus opciones. Para aplicar el cambio a una sesión abierta, cierra la sesión de esa cuenta y vuelve a iniciarla. Actualiza el relay a la versión de esta rama para habilitar ambos modos. Los relays anteriores siguen admitiendo un modo por cuenta.

## ADB integrado en el teléfono asistido

En Android 11 o posterior, abre **Configurar ADB de este teléfono** y toca **Vincular este teléfono**. En **Opciones de desarrollador → Depuración inalámbrica → Vincular con código**, responde a la notificación de JolufaSoft Remote con el código de seis dígitos. La app descubre el servicio mDNS del propio teléfono. En la notificación solo se ingresa el código de Android. Si el servicio no aparece, comprueba que Depuración inalámbrica esté activa y vuelve a abrir el cuadro de vinculación.

La app se autentica con una identidad propia, activa ADB TCP para el relay y comprueba que puede autenticarse en el puerto local. La activación se autoriza al vincular y Android puede hacer que el puerto también escuche en la red local. El operador se autentica con su propia clave. Acepta en el teléfono asistido la solicitud de Android si aparece.

Mientras la asistencia esté activada, la app intenta restablecer la conexión. Si Android desactiva por completo la depuración inalámbrica y ADB TCP deja de responder, activa Depuración inalámbrica nuevamente desde Ajustes. Este cambio del cliente utiliza el mismo relay que la 1.6.3.

El descubridor mDNS se porta de AdbMdns de Nightzuku y se usa tanto en la vinculación como en la recuperación del teléfono. El controlador de transporte y los reintentos reutilizan la lógica de AdbTcpController y NightDog; el proceso de arranque propio de Shizuku no forma parte de JolufaSoft Remote. Los componentes adaptados usan código de Nightzuku, licencia Apache 2.0, del [commit 14c7e33](https://github.com/joselofarias-byte/Nightzuku/commit/14c7e3347c60cf99bc1b616dcaf21e372ad7e019).

## Aplicaciones en el teléfono asistido

Abre **Aplicaciones** en la sesión de control y usa el menú de cada paquete. Puedes forzar la detención, congelar, descongelar, suspender, quitar la suspensión y abrir la confirmación de desinstalación de Android. Las acciones directas se limitan a paquetes de terceros del usuario activo y a una sesión ADB autorizada. El listado incluye paquetes de terceros sin icono de inicio. Puedes abrir también un gestor externo instalado en el teléfono y manejarlo desde la sesión.

## Avisos entre teléfonos

Actualiza `/etc/jremote-login/relay-login.py` con el archivo de esta versión y reinicia `jremote-login.service`. En los dos teléfonos, abre **Avisos entre teléfonos** en el menú de inicio y usa el mismo servidor y código privado generado por la app. En el origen elige SMS o llamadas y configura los filtros. En el destino habilita la recepción. La configuración está apagada al instalar. Mientras esté activa, Android muestra una notificación permanente. Sustituye el código en el origen y comparte el nuevo únicamente con el destino autorizado para revocar el anterior.

Para SMS concede el permiso de recepción si el instalador lo permite. Puedes habilitar el acceso a notificaciones de Android como alternativa para los mensajes que la app de SMS publica con contenido compatible. Para llamadas concede el rol de identificación de llamadas y, si quieres incluir los contactos, habilita el permiso de contactos. La vista previa de SMS es opcional.

Los eventos se cifran con AES-GCM y el relay conserva el contenido cifrado en memoria por hasta tres minutos. La recepción consulta el relay cada cinco segundos mientras está en marcha. Si el teléfono de origen pierde la conexión al llegar un evento, es posible que el aviso no se entregue.

## Inicio protegido del dispositivo asistido

Configura un bloqueo local y registra este equipo para recibir asistencia. En **Inicio del teléfono asistido** elige pantalla simple o solo notificación. Tocar el ícono solicita arrancar el servicio con el perfil ya autorizado. La notificación de servicio permanece visible y su acción **Administración** abre los ajustes protegidos. Con autenticación de Android, el diálogo biométrico se abre automáticamente.

La lista de equipos del operador muestra el estado que reporta el servicio y la hora de la última señal. Tras 45 segundos sin señales, el relay muestra el equipo como desconectado. Actualiza `/etc/jremote-login/relay-login.py` y reinicia `jremote-login.service` para habilitar estos estados. Un perfil anterior con túnel WebSocket puede usar su credencial actual para informar el estado. Si el perfil anterior no tiene credenciales de estado, inicia sesión nuevamente en el teléfono asistido.

## Cuidado y herramientas

El perfil vinculado puede compartir su ubicación, configurar zonas por nombre y radio, indicar aperturas de paquetes seleccionados y mandar un SMS de falta de Internet si lo habilita en ese teléfono. El seguimiento se inicia desde la pantalla y lleva una notificación visible. Mensajes emergentes, alarma e historial requieren la configuración previa en el asistido. El historial consulta hasta seis llamadas recibidas o perdidas o cuatro SMS recibidos de las últimas 48 horas si Android concede el permiso correspondiente. Los mensajes y los registros usan el canal cifrado de avisos. El equipo de destino debe activar la recepción de avisos para ver los resultados del historial.

**Herramientas del dispositivo** verifica la conectividad y permite reiniciar el servicio de asistencia. La restricción de instalaciones requiere que Android tenga JolufaSoft Remote configurado como propietario de dispositivo o perfil. En el control remoto, **Aplicaciones** muestra la memoria disponible que reporta el dispositivo y permite forzar la detención de paquetes de terceros seleccionados.

### Respaldo y restauración

En **Respaldo y restauración** crea un archivo cifrado con contraseña que conserva servidores, radios, coordenadas, filtros de SMS y llamadas y paquetes seleccionados. Excluye tokens, claves, sesiones, historiales y permisos. La restauración valida el archivo antes de reemplazar la configuración. Tendrás que volver a iniciar sesión y vincular los teléfonos.

Si se cierra el seguimiento de cuidado, al volver a tocar el ícono se reanuda cuando quedó configurado como activo y conserva sus permisos. La acción **Pausar seguimiento** lo desactiva.

### Mapa de la última posición

**Ver última ubicación en el mapa** dibuja la última posición, su precisión y hasta las ocho zonas recibidas más cercanas. El mapa usa MapLibre Native y OpenFreeMap de forma predeterminada. Puedes cambiar la URL HTTPS del estilo en **Proveedor del mapa** o apuntarla a un proveedor propio. La URL del mapa se conserva en el archivo de respaldo. El renderizador de mapa consulta al proveedor por las teselas del área visible. La recepción cifrada de las coordenadas sigue funcionando por el relay configurado.

### Versión y actualización remota

El título, la pantalla simple y la notificación visible muestran la versión de JolufaSoft Remote. Con el relay actualizado, la lista del controlador muestra también la versión que reportó el dispositivo asistido.

Desde una sesión autorizada entra en **Aplicaciones → Actualizar JolufaSoft Remote** y elige el APK firmado con el certificado permanente. El controlador verifica el paquete y el certificado antes de ofrecerlo. Se instala con la opción de reemplazo de Android y el sistema verifica la firma de la instalación existente. La sesión puede interrumpirse durante el reemplazo. El teléfono intenta restablecer el servicio si ya estaba configurado y conserva los permisos. Si el túnel no puede recuperarse, abre el ícono en el asistido. Vuelve a la lista del controlador para ver el nuevo estado y versión.

### Pulsar para hablar

En **Cuidado y localización**, mantén pulsado el botón para grabar hasta tres segundos y suelta para enviar. En el teléfono que recibe, habilita previamente **Permitir mensajes del teléfono vinculado** y **Reproducir notas de voz**. Los clips se cifran y el relay usa la cola de avisos. La grabación usa el micrófono de quien está pulsando el botón. Actualiza el relay para aceptar el tamaño de las notas.
