# JolufaSoft Remote 0.9.15-beta

## Actualización de un VPS con el relay HTTPS existente

En el VPS que atiende `remoto.jolufasoft.com`, descomprimí este paquete y ejecutá:

```bash
sudo bash update-relay-015.sh
sudo bash update-relay-015.sh --estado
```

El instalador verifica el código y ejecuta las pruebas locales antes de actualizar. Copia el código, el estado y su configuración automática previa a `/var/backups/jremote-login/`, reinicia la API y el transporte WebSocket y comprueba ambos.

La instalación busca automáticamente estas salidas, en este orden:

1. `/etc/jremote-login/smtp.env` con host y remitente ya configurados.
2. `/etc/jremote-login/cloudflare-email.token` si el servicio Email Sending está habilitado para el dominio. Este archivo es una credencial dedicada con permiso Email Sending: Edit, propiedad de root y modo 0600. El relay usa `registro@jolufasoft.com` por `smtp.mx.cloudflare.net:465`.
3. Postfix activo con un relay saliente configurado y un listener SMTP en `127.0.0.1:25`.

Si no hay una salida reconocible, instalá o habilitá un servicio saliente. El reenvío entrante de Cloudflare hacia Gmail sirve para recibir correo. Después de aprovisionar una salida, `sudo bash update-relay-015.sh --correo` vuelve a detectarla. La detección no pide datos por terminal ni envía mensajes a terceros. La entrega real se prueba pidiendo un código desde la APK.

Para volver al código anterior, usá `--revertir` con la ruta de respaldo que imprimió el instalador. La reversión reinstala los programas y conserva el estado actual. La copia del estado anterior queda junto al código anterior para recuperación.

## Prueba con dos Android

1. Instalá la APK en los dos teléfonos y elegí el mismo servidor HTTPS. En el controlador, tocá **Ingresar con correo**, pedí el código y verificá los ocho dígitos. Un correo verificado tiene su propio inventario. Cada dispositivo registrado con esa cuenta aparece al abrirla. El código vence a los diez minutos y sirve una sola vez.
2. En el asistido, tocá **Recibir asistencia sin cuenta**. Elegí un vínculo de 15 minutos, permanente, o permanente con contraseña. El código de vinculación de 10 caracteres vence en cinco minutos. El ID fijo identifica ese registro del teléfono. En el controlador ingresá el código, compará el número de confirmación y autorizá el vínculo en el asistido. Actualizá la lista del controlador.
3. En **Este dispositivo → Perfil**, elegí **Solo asistencia remota** y guardá. Configurá ADB y activá la asistencia con el consentimiento local. Conectá desde el controlador. Si elegiste contraseña, la app la pide al conectar. Usá **Retirar los vínculos de este teléfono** para revocar los accesos por código.
4. En el controlador, elegí **Respaldo de la cuenta → Guardar respaldo**. El próximo ingreso con el mismo correo y al mismo relay carga la configuración. Para comprobarlo, ingresá en un segundo Android o cerrá sesión y volvé a ingresar.

La copia de la cuenta incluye perfil, servidores, zonas, aplicaciones configuradas, intervalo, mapa, número de aviso y filtros de Cuidado y Avisos. Vive en el VPS y está asociada al correo verificado. Las contraseñas, claves del dispositivo, permisos de Android y consentimientos se gestionan en cada teléfono. El respaldo exportable cifrado sigue disponible por separado.

La vinculación entre cuentas y sin cuenta usa el relay HTTPS con WebSocket. El ingreso por correo y el acceso a equipos de la misma cuenta también pueden usar un relay Tailscale actualizado. La pareja permanente queda asociada al controlador que fue aprobado. Los dos equipos iniciales del relay conservan la compatibilidad del operador y dispositivo preconfigurados. Para equipos de otras cuentas, autorizá un vínculo explícito.

Las pruebas del paquete usan una API local y simulan el envío del correo. La prueba de entrega por SMTP se hace al solicitar el primer código desde la APK con tu servidor. La duplicación de pantalla requiere probar ADB y el dispositivo real.
