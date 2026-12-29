# OneDriveUI — Trabajo pendiente

**Última actualización:** 2026-12-29

Sólo lo que sigue abierto y lo que conviene no olvidar. Lo que ya se hizo, y por qué, está en
`git log`.

Cliente de escritorio para rclone en Linux que reproduce el cliente de OneDrive de Windows 11.
Python 3.14 + PySide6 6.11.2 (instalación de sistema, sin venv).

---

## Lo que queda

1. **Las 24 h de estrés de M6**, sin pérdida de datos, y cada invariante con su test.
2. **La suite pasa entera** (25 de diciembre de 2026), salvo los tests marcados `live` y seis del llavero,
   que necesitan la sesión real y no se han ejecutado. GitHub Actions la ejecuta en cada subida a
   `master` (`.github/workflows/tests.yml`), sin los `test_live_*`.
3. **"Elegir carpetas" está sin probar contra un montaje real.** Tiene tests; falta ver el reinicio del
   montaje que espera a que terminen las subidas.
4. **Un recorrido manual en la sesión gráfica real**: bandeja, Centro de actividad, pausa,
   recuperación tras `SIGKILL`, configuración, diálogos, compartir y papelera.
5. **Fijar, liberar espacio y descargar todo** de extremo a extremo con la cuenta real.
6. **La extensión en un Nautilus real**: `onedriveui --install-extension`, luego `nautilus -q`, y
   comprobar emblemas, columna Estado y menú contextual con `NAUTILUS_PYTHON_DEBUG=misc`. El tema del
   usuario es breeze-dark, que no conoce `emblem-onedriveui-*`, así que depende del respaldo hicolor.
7. **"Dejar de sincronizar este elemento" está sin probar en la cuenta real**: que el montaje se reinicia
   solo, un minuto después como pronto y sin subidas en curso, y que un fichero excluido en la raíz se
   recupera desde "Elegir carpetas". Los nombres con espacios, comillas, `%`, `$` y corchetes sí se han
   comprobado, con systemd y rclone reales sobre una carpeta local.
8. **El reparto de `app.py`, `config.py`, `rc/vfs.py` y `widgets/lists.py` no se ha ejecutado.** Sólo se
    ha comprobado leyendo el código. Lo primero que hay que probar es un arranque normal y un primer
    inicio completo: asistente, inicio de sesión, cuenta guardada y motor en marcha.
9. **Movimientos y borrados** sólo se registran en las carpetas vigiladas: los dos primeros niveles y las que
    se abren en Nautilus. Lo hecho en otro equipo o desde una terminal en otra carpeta no sale.
10. **El Centro de actividad nuevo está sin probar en la sesión real.** Sólo
    se ha dibujado con datos inventados y sin pantalla. Falta ver en GNOME Wayland dónde se abren la
    ventana y sus menús, "Open file" a través del portal, y una ráfaga real de miles de ficheros.
11. **El rediseño contra bloqueos (29 de diciembre de 2026) está sin confirmar en el uso diario.** Pasa la suite,
    y con un montaje desechable rclone congelado para la interfaz unos 250 ms una sola vez. Falta una sesión
    real de varios días sin avisos `GLib pump stalled` en el diario.
    El último paso del asistente (`SetupWizard.finalize`) todavía arranca rclone y monta en el hilo de la
    interfaz: la ventana se queda quieta mientras tanto, sólo en la primera configuración.

---

## Límites conocidos

- **La barra de progreso sólo da un porcentaje con un único fichero.** Con varios, los que acaban salen de la
  suma y la cifra iría hacia atrás; el avance por carpeta está en su propia línea.
- **Un fallo de transferencia tarda un minuto en contar como problema**, porque rclone reintenta solo y casi
  todos se arreglan a la segunda. Se cierra cuando el fichero se sube, se mueve o se borra.
- **Lo que el propio rclone expulsa de la caché no se vuelve a descargar**, aunque esté fijado:
  `RepinWatcher.on_log_lines()` no está conectado al diario. Lo que quedó a medias sí se reanuda al arrancar.
- **Si el montaje se atasca justo al abrir una carpeta nueva**, la extensión de Nautilus ya no espera (0,2 s como
  mucho), y Nautilus puede descargar ficheros de esa carpeta para dibujar sus miniaturas.
- **"View online" abre la página de planes de pago de Microsoft**, no el elemento: `Supervisor._do_open_web()` ignora
  `rel_path`.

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
perdió un documento real el 2026-09-01. El subdirectorio no elimina el peligro —es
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
  Los otros dos de `constants.py` — `WEB_ROOT` y `WEB_GET_MORE_STORAGE` — son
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
