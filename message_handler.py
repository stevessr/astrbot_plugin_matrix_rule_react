"""Matrix message handling for the rule-reaction plugin."""

import asyncio
import random

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .rules import select_dynamic_reaction
from .trigger_filter import MatrixRuleReactTriggerFilter


class MatrixRuleReactMessageMixin:
    """Provide reaction selection and Matrix message processing."""

    def _configured_bot_names(self, raw_config: dict) -> list[str]:
        """Normalize configured AstrBot robot names into a de-duplicated list.

        Accepts the current list form and the legacy single-string form so existing
        configurations keep working after the schema change.

        Args:
            raw_config: ``matrix_rule_react`` plugin configuration.

        Returns:
            Non-empty trimmed robot names in configuration order.
        """
        raw_names = raw_config.get("bot_name")
        configured_bot_names: list[str] = []
        if isinstance(raw_names, str):
            raw_names = [raw_names]
        elif not isinstance(raw_names, (list, tuple)):
            return configured_bot_names

        for item in raw_names:
            name = str(item or "").strip()
            if name and name not in configured_bot_names:
                configured_bot_names.append(name)
        return configured_bot_names

    def _matches_configured_bot(self, event: AstrMessageEvent) -> bool:
        """Check whether an event belongs to a configured AstrBot robot.

        AstrBot exposes the WebUI "robot name" as the platform instance ID returned by
        ``event.get_platform_id()``.

        Args:
            event: Incoming Matrix message or command event.

        Returns:
            ``True`` only when a non-empty configured name list contains the event's
            platform instance ID.
        """
        raw_config = self.config.get("matrix_rule_react", {})
        if not isinstance(raw_config, dict):
            return False

        configured_bot_names = self._configured_bot_names(raw_config)
        if not configured_bot_names:
            return False

        get_platform_id = getattr(event, "get_platform_id", None)
        if not callable(get_platform_id):
            return False
        try:
            current_bot_name = str(get_platform_id() or "").strip()
        except Exception as exc:
            logger.debug("Failed to read the AstrBot robot name: %s", exc)
            return False
        return current_bot_name in configured_bot_names

    async def _select_reaction(
        self,
        event: AstrMessageEvent,
        raw_config: dict,
        dynamic_rules_enabled: bool,
        condition_reaction_enabled: bool,
    ) -> str:
        """Select the reaction for the first matching dynamic or wake rule.

        Dynamic rules take precedence over the original AstrBot wake rule. This keeps
        each Matrix event limited to one reaction even when both features are enabled.
        Dynamic rule evaluation runs in a worker thread so regex and large rule sets do
        not block AstrBot's event loop.

        Args:
            event: Incoming Matrix message event.
            raw_config: ``matrix_rule_react`` plugin configuration.
            dynamic_rules_enabled: Whether dynamic rule matching is enabled.
            condition_reaction_enabled: Whether wake-condition reactions are enabled.

        Returns:
            Selected reaction key, or an empty string when no rule matches.
        """
        raw_rules = raw_config.get("rules", [])
        if dynamic_rules_enabled and isinstance(raw_rules, list) and raw_rules:
            pity_state = raw_config.get("_pity_state", {})
            if not isinstance(pity_state, dict):
                pity_state = {}
            dynamic_reaction = await asyncio.to_thread(
                select_dynamic_reaction,
                event,
                raw_rules,
                pity_state,
            )
            raw_config["_pity_state"] = pity_state
            if dynamic_reaction:
                return dynamic_reaction

        if not condition_reaction_enabled:
            return ""

        get_config = getattr(self.context, "get_config", None)
        if callable(get_config):
            try:
                astrbot_config = get_config(getattr(event, "unified_msg_origin", None))
            except Exception as exc:
                logger.debug("Failed to read AstrBot wake configuration: %s", exc)
                astrbot_config = {"wake_prefix": ["/"]}
        else:
            astrbot_config = {"wake_prefix": ["/"]}
        if not isinstance(astrbot_config, dict):
            astrbot_config = {"wake_prefix": ["/"]}
        if not MatrixRuleReactTriggerFilter(False).filter(event, astrbot_config):
            return ""

        raw_emojis = raw_config.get("emojis", [])
        if isinstance(raw_emojis, str):
            raw_emojis = [raw_emojis]
        elif not isinstance(raw_emojis, (list, tuple)):
            return ""

        emojis: list[str] = []
        for item in raw_emojis:
            emoji = str(item or "").strip()
            if emoji and emoji not in emojis:
                emojis.append(emoji)
        return random.choice(emojis) if emojis else ""

    async def handle_message(self, event: AstrMessageEvent) -> None:
        """Request one reaction for the first matching Matrix rule.

        Args:
            event: Incoming Matrix message event.

        Returns:
            None.
        """
        raw_config = self.config.get("matrix_rule_react", {})
        if not isinstance(raw_config, dict):
            return
        if not self._matches_configured_bot(event):
            return

        raw_condition_enabled = raw_config.get("enable", False)
        if isinstance(raw_condition_enabled, bool):
            condition_reaction_enabled = raw_condition_enabled
        elif isinstance(raw_condition_enabled, str):
            condition_reaction_enabled = raw_condition_enabled.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
                "enable",
                "enabled",
            }
        else:
            condition_reaction_enabled = False

        raw_dynamic_enabled = raw_config.get("dynamic_rules_enable", False)
        if isinstance(raw_dynamic_enabled, bool):
            dynamic_rules_enabled = raw_dynamic_enabled
        elif isinstance(raw_dynamic_enabled, str):
            dynamic_rules_enabled = raw_dynamic_enabled.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
                "enable",
                "enabled",
            }
        else:
            dynamic_rules_enabled = False

        if not condition_reaction_enabled and not dynamic_rules_enabled:
            return

        if str(event.get_sender_id() or "") == str(event.get_self_id() or ""):
            return

        message_obj = getattr(event, "message_obj", None)
        event_id = getattr(message_obj, "message_id", None)
        if not event_id:
            raw_message = getattr(message_obj, "raw_message", None)
            if isinstance(raw_message, dict):
                event_id = raw_message.get("event_id")
            else:
                event_id = getattr(raw_message, "event_id", None)
        if not str(event_id or "").strip():
            logger.debug(
                "Skipping Matrix rule reaction because the event ID is missing."
            )
            return

        emoji = await self._select_reaction(
            event,
            raw_config,
            dynamic_rules_enabled,
            condition_reaction_enabled,
        )
        if not emoji:
            return

        try:
            await event.react(emoji)
            logger.debug("Requested Matrix rule reaction: emoji=%r", emoji)
        except Exception as exc:
            logger.warning("Failed to request Matrix rule reaction: %s", exc)
