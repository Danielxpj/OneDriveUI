# OneDriveUI — Trabajo pendiente

**Última actualización:** 2026-12-25

Sólo lo que sigue abierto y lo que conviene no olvidar. Lo que ya se hizo, y por qué, está en
`git log`.

Cliente de escritorio para rclone en Linux que reproduce el cliente de OneDrive de Windows 11.
Python 3.14 + PySide6 6.11.2 (instalación de sistema, sin venv).

---

## Lo que queda

1. **Las 24 h de estrés de M6**, sin pérdida de datos, y cada invariante con su test.
2. **Tests desactualizados.** La suite no se ha ejecutado con los últimos cambios. Hay tests que
   describen un comportamiento que ya no existe: `tests/test_selective.py` todavía exige el
   `--resync` de bisync, que se borró, y que sin él "Elegir carpetas" se niegue a guardar;
   `tests/test_ui_settings.py` espera cuatro secciones en Configuración y hay cinco.
3. **"Elegir carpetas" está sin probar contra un montaje real**, y sin tests propios para lo nuevo:
   Guardar desactivado hasta que llega el listado, las exclusiones anidadas que el diálogo no
   muestra, y el reinicio del montaje que espera a que terminen las subidas.
4. **Tests del cableado de `build_engine()`.** Casi todos los fallos graves han salido de ahí:
   servicios construidos sin conectar, o conectados a nada, que ningún test de unidad puede ver.
5. **No hay CI.** Nada ejecuta la suite salvo quien se acuerde de hacerlo.
6. **Un recorrido manual en la sesión gráfica real**: bandeja, Centro de actividad, pausa,
   recuperación tras `SIGKILL`, configuración, diálogos, compartir y papelera.
7. **Fijar, liberar espacio y descargar todo** de extremo a extremo con la cuenta real.
8. **La extensión en un Nautilus real**: `onedriveui --install-extension`, luego `nautilus -q`, y
   comprobar emblemas, columna Estado y menú contextual con `NAUTILUS_PYTHON_DEBUG=misc`. El tema del
   usuario es breeze-dark, que no conoce `emblem-onedriveui-*`, así que depende del respaldo hicolor.
9. **"Dejar de sincronizar este elemento" no sirve para un fichero suelto.** `exclude_rule()` termina
   siempre la regla en `/`, que en rclone sólo casa con directorios. Además la exclusión queda
   anotada, pero no llega al montaje hasta que se guarda "Elegir carpetas" o el montaje se reinicia.
10. **`WEB_RESTORE` es una constante muerta.** Su sitio natural es el botón primario del diálogo de
    borrado masivo ("Restore files"), que hoy cierra el diálogo y no lleva a ninguna parte. Decisión
    pendiente: cablearlo (restaurar primero desde nuestra papelera, la web como salida) o borrarla.
11. **El reparto de `app.py`, `config.py`, `rc/vfs.py` y `widgets/lists.py` no se ha ejecutado.** Sólo se
    ha comprobado leyendo el código. Lo primero que hay que probar es un arranque normal y un primer
    inicio completo: asistente, inicio de sesión, cuenta guardada y motor en marcha.

---

## Fallos vistos al leer el código

Ninguno está corregido ni reproducido con la aplicación en marcha. La causa de todos se ha confirmado
leyendo el código.

- **"Acerca de" no muestra la versión de rclone.** `AboutPage._rclone_version()` llama a
  `ops.core_version()` sin el argumento obligatorio `ep`, y el `except` se traga el error.
- **"No volver a mostrar" no sirve de nada.** La respuesta se guarda, pero nadie llama a
  `was_dismissed()` antes de abrir el diálogo.
- **Hay opciones de rclone que no avisan de que hace falta reiniciar.** A `RESTART_REQUIRED_KEYS` le
  faltan once claves de la página que también son argumentos del montaje: `attr_timeout_ms`,
  `read_chunk_size_limit_mb`, `tpslimit`, `tpslimit_burst`, `retries`, `low_level_retries`,
  `fast_fingerprint`, `file_perms`, `dir_perms`, `cache_dir` y `extra_args`.
- **El tamaño de bloque de subida pide reiniciar aunque el valor no haya cambiado**, o no se haya podido
  guardar en `config.json`: `RclonePage._write_backend()` no mira el resultado de `_write()`.
- **El límite de ancho de banda reescribe `config.json` en cada paso del control**, porque usa
  `valueChanged` y no `editingFinished`.
- **Con varias cuentas, el Centro de actividad puede enseñar la cuota de otra.** `BUS.quota_updated` no
  lleva el id de la cuenta y la ventana pinta la que llegue.
- **Con varias cuentas, cada orden de Nautilus llega a todas.** `_wire_ipc()` conecta la señal una vez
  por cuenta: pausar o reanudar afecta a todas, y una acción sobre un fichero deja un aviso "is outside"
  por cada cuenta que no es la suya.
- **La tarjeta "Manage backup" no hace nada.** Se puede pulsar, pero su clic no está conectado.
- **El socket de Nautilus queda en disco al salir.** Nadie llama a `IpcServer.stop()`; el siguiente
  arranque lo limpia.
- **Textos que parecen copiados de otro sitio.** `StopBackupDialog`, que hoy no se abre desde ninguna
  parte, usa el aviso de "Elegir carpetas"; el coste en "Elegir carpetas" usa el texto de liberar
  espacio; y la tarjeta de diagnóstico de "Acerca de" se titula "Where are my files".

---

## Cómo retomar

```bash
cd ~/OneDriveUI
QT_QPA_PLATFORM=offscreen python3 -m pytest -q     # ~3 min
python3 -m onedriveui --doctor                     # qué falta en esta máquina
python3 -m onedriveui --state                      # el estado real, sin interfaz
```

Los documentos que mandan sobre el código están en `docs/`:

| Documento | Para qué sirve |
|---|---|
| `docs/BUILD_PLAN.md` | Los 15 paquetes, qué ficheros posee cada uno y sus criterios de aceptación |
| `docs/CONTRACTS.md` | Firmas congeladas. Todo el código nuevo se escribe contra estas |
| `docs/ARCHITECTURE.md` | §3 invariantes · §5 procesos · §6 máquina de estados · §7 hilos · §9 config · §10 DDL |
| `docs/research/*.md` | 8 documentos verificados empíricamente contra esta máquina |

---

## Cómo probarlo a mano

```bash
scripts/livetest.sh --doctor     # cada autocomprobación, contra tu cuenta real
scripts/livetest.sh --status     # una instantánea JSON
scripts/livetest.sh              # la interfaz, en tu pantalla real
scripts/livetest.sh --teardown   # deshacerlo todo
scripts/preview.py --list        # ventanas y diálogos que se pueden abrir sueltos
scripts/preview.py settings      # abrir uno
scripts/preview.py --all --shot /tmp/ui   # un PNG de cada uno, sin pantalla
```

**`scripts/livetest.sh` monta un subdirectorio dedicado, no la unidad entera.** Crea
`onedrive:OneDriveUI-test` (la única escritura que hace en tu cuenta), un remoto `alias`
`onedriveui_test:` que apunta exactamente a esa carpeta, y monta *eso* en `~/.onedriveui-test`. El
cliente no puede ver nada más de tu cuenta: el alias es su universo entero.

**El punto es un directorio oculto a propósito.** Un segundo OneDrive en la barra lateral de Nautilus,
justo debajo del real, es una buena manera de dejar un fichero donde no va. GLib decide qué mostrar
ahí en `g_unix_mount_guess_should_display`, y una de sus reglas oculta cualquier montaje cuyo camino
contenga un componente con punto. Comprobado en glib 2.88.3: montar en `~/zz-hidetest` produjo una
entrada en la barra lateral; montar en `~/.zz-hidetest-dot/mnt` no produjo ninguna. (`-o x-gvfs-hide`
no sirve: `fusermount3` descarta las opciones que no conoce antes de que lleguen al núcleo.) Para
abrirlo: `Ctrl+L` en Nautilus y escribir el camino, o `Ctrl+H` para ver los ocultos.

La razón es concreta. La primera versión montaba `onedrive:` una segunda vez, junto al montaje que ya
tenías. Dos montajes del mismo remoto tienen cada uno su propia caché de directorios y ninguno sabe
del otro; renombrar en uno deja al otro con el listado viejo durante `--dir-cache-time`. Un renombrado
hecho contra ese listado viejo hace lo que rclone siempre hace al sobreescribir: borra el destino y
luego mueve el origen. El borrado llega al servidor; el movimiento falla con `itemNotFound`. Así se
perdió `LEY CANNABIS obsoleta.docx` el 2026-09-01. El subdirectorio no elimina el peligro —es
inherente a dos montajes de una cuenta— lo encierra en una carpeta que existe para pruebas. El script
además baja `dir_cache_time_s` de una hora a un minuto, para que la ventana de desacuerdo sea corta.

`--teardown` para las unidades, desmonta, borra el remoto alias y el estado local, y **deja la carpeta
en la nube a propósito**: borrar una carpeta de tu cuenta real no es algo que el script haga por ti
(`rclone purge onedrive:OneDriveUI-test`). Tambien desmonta y limpia el montaje visible
de la version anterior, `~/OneDriveUI-test`, y borra su cuenta de la configuracion.

Lo que el script **no** hace: ejecutar el wizard (escribiría `RCLONE_TEST` en la raíz), instalar la
extensión de Nautilus, instalar iconos ni configurar el autoarranque. Todo eso son órdenes aparte.

---

## Cosas que no hay que olvidar

- **El montaje actual del usuario lleva `--onedrive-chunk-size 30M` en la línea de órdenes**, lo que
  renombra el sistema de ficheros a `onedrive{MxOuf}:` y deja huérfana la caché VFS. Por eso hay dos
  árboles abandonados en `~/.cache/rclone/vfs/`. El invariante I1 lo prohíbe; el panel "Acerca de"
  ofrece recuperarlos y `Supervisor.reclaim_orphaned_cache()` los borra con las dos guardas puestas.
- **Puertos 5572, 5573 y 53682 prohibidos.** Para pruebas, levantar un `rclone rcd` propio en el
  rango 17800–17899 y matarlo al terminar.
- **Nunca mutar el remoto real `onedrive:`.** Solo lecturas: `about`, `lsjson`, `backend features`.
- **Hay bandeja en esta máquina.** `gnome-extensions list` muestra `appindicatorsupport@rgcjonas.gmail.com`
  y `busctl --user list` muestra `org.kde.StatusNotifierWatcher` en poder de gnome-shell. No hace
  falta el repliegue documentado, pero `ui/tray.available()` sigue comprobándolo — y devuelve `False`
  sin `QApplication`, porque `isSystemTrayAvailable()` **segfaultea** si se llama antes.
- **`strings.py` ganó una clave nueva**, `DIALOG.REMOVE_LINK` ("Remove link"). La tabla congelada no
  nombraba el control que WP-13 tiene que mostrar deshabilitado, y un literal en el diálogo habría
  incumplido la regla de que ninguna cadena visible vive fuera de `strings.py`.
- **Los enlaces web caducan y nadie avisa.** `WEB_RECYCLE_BIN` pasó de
  `?id=recyclebin` a `/recycle` (corregido el 2026-09-01, reportado desde un clic real).
  Los otros tres de `constants.py` — `WEB_ROOT`, `WEB_GET_MORE_STORAGE`, `WEB_RESTORE` — son
  de la misma cosecha y **no están verificados**. El de la papelera es el que más importa:
  rclone no puede listar la papelera de OneDrive, así que ese enlace es la única ruta del
  usuario a lo que borró desde el gestor de archivos.
- Los 16 invariantes duros están en `ARCHITECTURE.md` §3 y se aplican en `rc/guards.py`.
- **Nunca dos montajes de la misma cuenta.** Fue lo que borró un fichero real; `validate()` rechaza
  dos cuentas sobre el mismo remoto o el mismo punto de montaje, y `scripts/livetest.sh` usa un
  subdirectorio con alias por la misma razón.
- **No hay topología B (bisync), y es a propósito.** Este cliente monta el remoto; una segunda copia
  local sincronizada es "crear otra unidad", que el usuario prohibió. `validate()` rechaza
  `offline_folder.enabled`.
- **Las reglas de "Elegir carpetas" son argumentos del montaje**: sólo existen para rclone cuando se
  reescribe la unidad *y* se reinicia. Volver a marcar una carpeta con guion recupera todo lo que
  tiene dentro, incluidas las exclusiones anidadas que el diálogo no muestra.
- **Objetos Qt entre hilos.** Los fallos más esquivos han sido todos de esta familia: PySide recolecta
  el envoltorio de un objeto que otro hilo sigue usando, o un resultado llega a una ventana ya cerrada.
  Un `QTimer` tampoco dispara desde un hilo del `IOPool`.
