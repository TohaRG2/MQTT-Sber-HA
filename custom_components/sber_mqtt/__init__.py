"""Sber MQTT Bridge — кастомная интеграция Home Assistant.

Связывает устройства HA с экосистемой Сбер Умный дом через MQTT брокер.

Жизненный цикл интеграции:
  1. async_setup_entry()  — загрузка устройств, подключение к MQTT,
                            регистрация панели и HTTP API
  2. async_unload_entry() — отключение от MQTT, очистка ресурсов
  3. async_update_entry() — применение новых учётных данных без перезапуска HA

Все рабочие объекты хранятся в hass.data[DOMAIN][entry.entry_id]:
  mqtt_client     — MQTT клиент (SberMQTTClient)
  device_registry — хранилище устройств (SberDeviceRegistry)
  serializer      — формирует MQTT payload (SberSerializer)
  state_tracker   — отслеживает изменения состояний HA (StateTracker)
  command_handler — выполняет команды от Сбера (HACommandHandler)
  config          — словарь настроек из config entry

Глобальные флаги (_HTTP_VIEWS_REGISTERED, _PANEL_REGISTERED):
  HTTP API и боковая панель регистрируются ОДИН РАЗ за жизнь процесса HA.
  При reload интеграции повторная регистрация не происходит — это сделано
  намеренно, т.к. повторный вызов вызывал бы ошибку «route already exists».

Architecture:
  - Config Flow handles initial MQTT credentials setup
  - SberDeviceRegistry persists user-defined devices across restarts
  - SberMQTTClient maintains connection to Sber broker
  - StateTracker subscribes to HA state changes and pushes to Sber
  - HACommandHandler translates Sber commands into HA service calls
  - REST API views serve the management SPA panel
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .device_registry import SberDeviceRegistry
from .mqtt_client import SberMQTTClient
from .sber_serializer import SberSerializer
from .state_tracker import StateTracker
from .ha_command_handler import HACommandHandler
from .state_builder import build_current_state_payload

_LOGGER = logging.getLogger(__name__)

# Guards: HTTP views and panel must only be registered once per HA process lifetime.
# They survive config entry reloads — re-registering would raise an error.
# Флаги регистрации — HTTP API регистрируется только один раз
# за жизнь процесса HA. При reload интеграции повторная регистрация
# не нужна и вызвала бы ошибку «route already exists».
# Панель перерегистрируется при каждом setup (с актуальным токеном в URL).
_HTTP_VIEWS_REGISTERED = False


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Инициализация интеграции при загрузке HA или после добавления через UI."""
    global _HTTP_VIEWS_REGISTERED

    hass.data.setdefault(DOMAIN, {})

    # Объединяем data и options — options перезаписывают data при обновлении учётных данных
    config: dict[str, Any] = {**entry.data, **entry.options}

    # 1. Persistent device storage
    device_registry = SberDeviceRegistry(hass)
    await device_registry.async_load()

    # 2. Stateless serializer
    serializer = SberSerializer()

    # 3. HA command handler
    command_handler = HACommandHandler(hass)
    command_handler.set_user_id(config.get("user_id"))

    # 4. MQTT client — all callbacks are closures over hass/registry/serializer
    #    No circular references, no access to private attributes
    mqtt_client = SberMQTTClient(
        hass=hass,
        config=config,
        on_command=_make_on_command(device_registry, command_handler),
        on_status_request=_make_on_status_request(hass, device_registry, serializer),
        on_config_request=_make_on_config_request(device_registry, serializer),
    )

    # Устанавливаем колбэк для повторной отправки config/status после переподключения
    mqtt_client.set_on_reconnect_callback(
        lambda: _async_on_reconnect(hass, entry.entry_id, device_registry, serializer)
    )
    
    connected = await hass.async_add_executor_job(mqtt_client.connect)
    if not connected:
        _LOGGER.error(
            "Could not connect to Sber MQTT broker. "
            "Check credentials via integration options. "
            "Auto-reconnect started — will retry when network is available."
        )
        # Запускаем автоматическое переподключение
        mqtt_client.start_auto_reconnect()

    # 5. State tracker
    state_tracker = StateTracker(
        hass=hass,
        serializer=serializer,
        publish_status_fn=mqtt_client.publish_status,
        get_devices_fn=lambda: device_registry.devices,
        update_last_state_fn=device_registry.async_update_last_state,
    )
    state_tracker.start()

    # 6. Store in hass.data
    hass.data[DOMAIN][entry.entry_id] = {
        "entry_id": entry.entry_id,
        "device_registry": device_registry,
        "mqtt_client": mqtt_client,
        "serializer": serializer,
        "state_tracker": state_tracker,
        "command_handler": command_handler,
        "config": config,
    }

    # 7. HTTP views — register once per HA process lifetime
    if not _HTTP_VIEWS_REGISTERED:
        _register_http_views(hass)
        _HTTP_VIEWS_REGISTERED = True

    # 8. Sidebar panel — перерегистрируем при каждом setup
    await _async_register_panel(hass)

    # 9. Publish initial config to Sber
    if connected:
        if device_registry.devices:
            payload = serializer.build_config_payload(device_registry.devices)
            _LOGGER.info(
                "Sber MQTT startup: publishing config for %d devices: %s",
                len(device_registry.devices),
                list(device_registry.devices.keys()),
            )
            _LOGGER.info("Sber MQTT config payload: %s", payload)
            mqtt_client.publish_config(payload)
        else:
            _LOGGER.info("Sber MQTT startup: no devices configured yet, skipping config publish")
    else:
        _LOGGER.warning("Sber MQTT startup: not connected, config publish skipped")

    # 10. Регистрируем сервисы
    _async_register_services(hass)
    
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Выгрузка интеграции: остановка отслеживания и отключение от MQTT."""
    data = hass.data[DOMAIN].pop(entry.entry_id, {})
    if tracker := data.get("state_tracker"):
        tracker.stop()
    if client := data.get("mqtt_client"):
        # Останавливаем автопереподключение перед отключением
        client.stop_auto_reconnect()
        await hass.async_add_executor_job(client.disconnect)
    return True


async def _async_on_reconnect(
    hass: HomeAssistant,
    entry_id: str,
    device_registry: SberDeviceRegistry,
    serializer: SberSerializer,
) -> None:
    """Колбэк, вызываемый после успешного переподключения к MQTT.

    Повторно отправляет конфигурацию и состояния устройств в Сбер,
    чтобы восстановить синхронизацию после потери связи.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not entry_data:
        return

    mqtt_client: SberMQTTClient = entry_data.get("mqtt_client")
    if not mqtt_client or not mqtt_client.is_connected:
        return

    _LOGGER.info("Sber MQTT: переподключение успешно — отправляем config и status")

    # Повторно отправляем конфигурацию устройств
    if device_registry.devices:
        payload = serializer.build_config_payload(device_registry.devices)
        mqtt_client.publish_config(payload)
        _LOGGER.info("Sber MQTT: config переотправлен для %d устройств", len(device_registry.devices))

    # Повторно отправляем корневой статус
    root_payload = serializer.build_root_state_payload()
    mqtt_client.publish_status(root_payload)
    _LOGGER.info("Sber MQTT: root status переотправлен")


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Перезагружает интеграцию после изменения учётных данных в OptionsFlow.

    Исключение — user_id (пользователь HA, от имени которого фиксируются
    команды): он применяется к command_handler сразу в API-обработчике,
    поэтому перезагрузка (с переподключением MQTT) не требуется.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    if entry_data.pop("_skip_reload_once", False):
        _LOGGER.info("Sber MQTT: обновлён только user_id — перезагрузка не требуется")
        return
    _LOGGER.info("Учётные данные Sber MQTT обновлены — перезагружаем интеграцию")
    await hass.config_entries.async_reload(entry.entry_id)


# ── Сервисы Home Assistant ─────────────────────────────────────────────────

_SERVICES_REGISTERED = False


def _async_register_services(hass: HomeAssistant) -> None:
    """Регистрирует сервисы HA для интеграции sber_mqtt.
    
    Сервисы регистрируются один раз за жизнь процесса HA.
    """
    global _SERVICES_REGISTERED
    if _SERVICES_REGISTERED:
        return
    _SERVICES_REGISTERED = True
    
    async def _handle_reconnect(call) -> None:
        """Обработчик сервиса sber_mqtt.reconnect — принудительное переподключение."""
        data = _get_active_entry_data(hass)
        if not data:
            _LOGGER.error("Sber MQTT: интеграция не загружена")
            return
        
        mqtt_client: SberMQTTClient = data["mqtt_client"]
        _LOGGER.info("Sber MQTT: сервис reconnect — принудительное переподключение")
        
        # Останавливаем автопереподключение перед ручным
        mqtt_client.stop_auto_reconnect()
        
        ok = await hass.async_add_executor_job(mqtt_client.reconnect)
        
        if ok:
            _LOGGER.info("Sber MQTT: переподключение успешно")
            # Вызываем колбэк для повторной отправки config/status
            if mqtt_client._on_reconnect_callback:
                try:
                    await mqtt_client._on_reconnect_callback()
                except Exception as exc:
                    _LOGGER.error("Ошибка в колбэке переподключения: %s", exc)
        else:
            _LOGGER.warning("Sber MQTT: переподключение не удалось, запускаем автопереподключение")
            mqtt_client.start_auto_reconnect()
    
    # Регистрируем сервис reconnect
    hass.services.async_register(
        DOMAIN,
        "reconnect",
        _handle_reconnect,
    )
    _LOGGER.info("Sber MQTT: сервис sber_mqtt.reconnect зарегистрирован")


# ── HTTP views (REST API) ─────────────────────────────────────────────────

def _register_http_views(hass: HomeAssistant) -> None:
    """Регистрирует REST API views. Вызывается один раз за жизнь процесса HA."""
    from .api_views import (
        SberDevicesView,
        SberDeviceView,
        SberHAEntitiesRelayView,
        SberHASensorsView,
        SberHAEntitiesClimateView,
        SberHAEntitiesVacuumView,
        SberHAEntitiesValveView,
        SberHAEntitiesLightView,
        SberHAEntitiesCoverView,
        SberHAEntitiesWaterLeakView,
        SberHAEntitiesHumidifierView,
        SberHAEntitiesNumberView,
        SberHAEntitiesWaterHeaterView,
        SberHAEntitiesSocketView,
        SberHAEntitiesSmokeView,
        SberHAEntitiesDoorView,
        SberHAEntitiesAirView,
        SberHAEntitiesRadiatorView,
        SberHAEntitiesFanView,
        SberHAEntitiesTVView,
        SberHAEntitiesWaterSensorView,
        SberHAEntitiesIntercomView,
        SberHAEntitiesSensorPirView,
        SberHAAutomationTriggersView,
        SberHAEventButtonsView,
        SberHAEntitiesAirPurifierView,
        SberPublishConfigView,
        SberPublishStatusView,
        SberPanelView,
        SberDeviceTypesView,
        SberSettingsView,
        SberConnectionStatusView,
        # Dev Tools
        SberDevConfigRawView,
        SberDevStateView,
        SberDevStateRawView,
        SberDevCommandsHistoryView,
        SberDevCommandsStreamView,
        SberDevPanelView,
        SberDevToolsExistsView,
        SberDevReconnectView,
    )
    from .api_devtools import (
        # Device Tracking
        SberDevTrackingStartView,
        SberDevTrackingStopView,
        SberDevTrackingInfoView,
        SberDevTrackingClearView,
        SberDevTrackingStreamView,
    )
    hass.http.register_view(SberDevicesView(hass))
    hass.http.register_view(SberDeviceView(hass))
    hass.http.register_view(SberHAEntitiesRelayView(hass))
    hass.http.register_view(SberHASensorsView(hass))
    hass.http.register_view(SberHAEntitiesClimateView(hass))
    hass.http.register_view(SberHAEntitiesVacuumView(hass))
    hass.http.register_view(SberHAEntitiesValveView(hass))
    hass.http.register_view(SberHAEntitiesLightView(hass))
    hass.http.register_view(SberHAEntitiesCoverView(hass))
    hass.http.register_view(SberHAEntitiesWaterLeakView(hass))
    hass.http.register_view(SberHAEntitiesHumidifierView(hass))
    hass.http.register_view(SberHAEntitiesNumberView(hass))
    hass.http.register_view(SberHAEntitiesWaterHeaterView(hass))
    hass.http.register_view(SberHAEntitiesSocketView(hass))
    hass.http.register_view(SberHAEntitiesSmokeView(hass))
    hass.http.register_view(SberHAEntitiesDoorView(hass))
    hass.http.register_view(SberHAEntitiesAirView(hass))
    hass.http.register_view(SberHAEntitiesRadiatorView(hass))
    hass.http.register_view(SberHAEntitiesFanView(hass))
    hass.http.register_view(SberHAEntitiesTVView(hass))
    hass.http.register_view(SberHAEntitiesWaterSensorView(hass))
    hass.http.register_view(SberHAEntitiesIntercomView(hass))
    hass.http.register_view(SberHAEntitiesSensorPirView(hass))
    hass.http.register_view(SberHAAutomationTriggersView(hass))
    hass.http.register_view(SberHAEventButtonsView(hass))
    hass.http.register_view(SberHAEntitiesAirPurifierView(hass))
    hass.http.register_view(SberPublishConfigView(hass))
    hass.http.register_view(SberPublishStatusView(hass))
    hass.http.register_view(SberPanelView(hass))
    hass.http.register_view(SberDeviceTypesView(hass))
    hass.http.register_view(SberSettingsView(hass))
    hass.http.register_view(SberConnectionStatusView(hass))
    # Dev Tools
    hass.http.register_view(SberDevConfigRawView(hass))
    hass.http.register_view(SberDevStateView(hass))
    hass.http.register_view(SberDevStateRawView(hass))
    hass.http.register_view(SberDevCommandsHistoryView(hass))
    hass.http.register_view(SberDevCommandsStreamView(hass))
    hass.http.register_view(SberDevPanelView(hass))
    hass.http.register_view(SberDevToolsExistsView(hass))
    hass.http.register_view(SberDevReconnectView(hass))
    # Device Tracking
    hass.http.register_view(SberDevTrackingStartView(hass))
    hass.http.register_view(SberDevTrackingStopView(hass))
    hass.http.register_view(SberDevTrackingInfoView(hass))
    hass.http.register_view(SberDevTrackingClearView(hass))
    hass.http.register_view(SberDevTrackingStreamView(hass))


# ------------------------------------------------------------------ #
# Panel
# ------------------------------------------------------------------ #

async def _async_register_panel(hass: HomeAssistant) -> None:
    """Регистрирует панель в боковом меню HA и статические файлы www/.

    Панель открывается через динамический эндпоинт /api/sber_mqtt/panel.
    Статика (panel.css, panel.js) раздаётся через /local/sber_mqtt/.
    """
    from homeassistant.components import frontend

    # Статические файлы из www/ → /local/sber_mqtt/
    www_path = Path(__file__).parent / "www"
    try:
        hass.http.register_static_path(
            "/local/sber_mqtt", str(www_path), cache_headers=False
        )
    except Exception:
        pass  # уже зарегистрирован при reload

    # Удаляем старую панель если уже зарегистрирована
    if "sber_mqtt_panel" in hass.data.get("frontend_panels", {}):
        try:
            frontend.async_remove_panel(hass, "sber_mqtt_panel")
        except Exception:
            pass

    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Sber MQTT",
        sidebar_icon="mdi:connection",
        frontend_url_path="sber_mqtt_panel",
        config={"url": "/api/sber_mqtt/panel"},
        require_admin=True,
    )
    _LOGGER.info("Панель Sber MQTT зарегистрирована")


# ── Фабрики колбэков (замыкания) ──────────────────────────────────────────
# Используем замыкания чтобы не передавать hass и другие объекты
# напрямую в MQTT клиент — это предотвращает циклические ссылки.

def _make_on_command(
    device_registry: SberDeviceRegistry,
    command_handler: HACommandHandler,
):
    """Создаёт колбэк для обработки команд от Сбера."""
    async def _on_command(device_id: str, states: list) -> None:
        """Находит устройство по ID и передаёт команду в HACommandHandler."""
        device = device_registry.get_device(device_id)
        if not device:
            _LOGGER.warning("Команда от Сбера для неизвестного устройства: %s", device_id)
            return
        await command_handler.async_handle_command(device, states)
    return _on_command


def _make_on_status_request(
    hass: HomeAssistant,
    device_registry: SberDeviceRegistry,
    serializer: SberSerializer,
):
    async def _on_status_request(device_ids: list) -> None:
        """Отвечает на запрос Сбера о текущих состояниях устройств."""
        entry_data = _get_active_entry_data(hass)
        if not entry_data:
            return
        mqtt_client: SberMQTTClient = entry_data["mqtt_client"]

        # Always respond to root HUB status request
        if not device_ids or "root" in device_ids:
            root_payload = serializer.build_root_state_payload()
            mqtt_client.publish_status(root_payload)
            _LOGGER.info("Sber status: published root HUB state")

        # Respond for registered devices
        devices = device_registry.devices
        targets = (
            {k: v for k, v in devices.items() if k in device_ids}
            if device_ids else devices
        )
        _LOGGER.info("Sber status_request: publishing state for %d devices", len(targets))
        for device_id, device in targets.items():
            payload = build_current_state_payload(hass, device_id, device, serializer)
            if payload:
                # Устанавливаем контекст для DevTools tracking
                try:
                    from .api_devtools import devtools_set_tracking_ha_state_context
                    devtools_set_tracking_ha_state_context({
                        "entity_id": "—",
                        "state_before": "—",
                        "state_after": "—",
                        "device_id": device_id,
                        "device_type": device.get("device_type", "unknown"),
                        "trigger": "sber_status_request",
                    })
                except Exception:
                    pass
                _LOGGER.info("Sber status payload for %s: %s", device_id, payload)
                mqtt_client.publish_status(payload)
            else:
                _LOGGER.warning("Sber status: could not build payload for device %s", device_id)
    return _on_status_request


def _make_on_config_request(
    device_registry: SberDeviceRegistry,
    serializer: SberSerializer,
):
    async def _on_config_request() -> None:
        """Отвечает на запрос Сбера о конфигурации устройств.

        mqtt_client получается в момент вызова (не хранится в замыкании)
        чтобы избежать циклических ссылок при reload интеграции.
        """
        pass
    return _on_config_request


def _get_active_entry_data(hass: HomeAssistant) -> dict | None:
    """Находит данные активной записи интеграции в hass.data."""
    for val in hass.data.get(DOMAIN, {}).values():
        if isinstance(val, dict) and "mqtt_client" in val:
            return val
    return None


