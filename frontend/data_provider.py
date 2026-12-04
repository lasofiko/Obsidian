"""Единая точка получения трёх связанных наборов для конструктора."""

from copy import deepcopy

from frontend.mock_data import COMPANIES, EVENTS, TRIGGERS


def load_data():
    return deepcopy((COMPANIES, EVENTS, TRIGGERS))
