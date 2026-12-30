# Tapo Cloud Plug and Camera

Home Assistant integration that reaches TP-Link Tapo plugs and cameras through the Tapo cloud, so they can be on another network.

- Plugs: on/off and energy readings
- Cameras: live view with sound, privacy mode, and buttons to turn cameras with a motor

Unofficial and not affiliated with TP-Link. TP-Link can change its cloud at any time. The TP-Link password is stored in Home Assistant and its backups.

## Credits

Modified in December 2026 by merging two GPL-3.0 projects:

- [vicmiletsky/Tapo](https://github.com/vicmiletsky/Tapo) (commit 7e8ed43): everything except the camera live view. A fork of [HallyAus/Tapo](https://github.com/HallyAus/Tapo).
- [GizzyUwU/tapo-ha](https://github.com/GizzyUwU/tapo-ha) (commit 085c79f): the camera live view, ported without playback, events and quality selection.
- The camera movement request follows [noriellecruz/ontapo](https://github.com/noriellecruz/ontapo) (MIT); the privacy mode request follows [JurajNyiri/pytapo](https://github.com/JurajNyiri/pytapo) (MIT).

Changes: added `audio.py`, `button.py`, `camera.py` and the relay calls in `api.py`; removed the brand images; renamed.

License: [GPL-3.0](LICENSE).
