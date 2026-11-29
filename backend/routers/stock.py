from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.schemas.stock import StockProductResponse, StockSizeResponse, StockUpdate
from backend.services.auth_service import get_current_admin
from backend.services.stock_service import (
    StockConflictError,
    StockProductNotFoundError,
    StockService,
    StockSizeNotFoundError,
)

router = APIRouter(prefix="/api/stock", tags=["stock"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
# Остатки — внутренняя кухня магазина: и чтение, и правка только для админа
admin_only = [Depends(get_current_admin)]


@router.get("/", response_model=list[StockProductResponse], dependencies=admin_only)
async def list_stock(db: DbDep):
    return await StockService(db).list_all()


@router.patch("/{product_id}", response_model=StockSizeResponse, dependencies=admin_only)
async def set_stock(product_id: int, data: StockUpdate, db: DbDep):
    try:
        return await StockService(db).set_quantity(product_id, data.size, data.quantity, data.expected)
    except StockConflictError as e:
        # Фронтенд на 409 сам перечитывает остатки — текст лишь объясняет, что произошло
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"число уже поменяли в другом окне, сейчас {e.current} шт. Повторите правку, если она ещё нужна",
        )
    except StockProductNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Товар не найден")
    except StockSizeNotFoundError:
        # обычно так бывает, когда размер убрали в карточке, пока страница склада была открыта
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Такого размера у товара уже нет — обновите страницу",
        )
