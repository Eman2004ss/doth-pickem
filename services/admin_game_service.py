"""Admin game removal and standings repair in one database transaction."""
from datetime import datetime

from database.db import SessionLocal
from database.models import Game, Pick, User, Week, Leaderboard, WeeklyWinner, SystemLog
from database.extra_models import TiebreakerPick, SpecialPick, SpecialBonus
from utils.constants import (RIVALRY_WEEK_NUMBERS, RIVALRY_WEEK_WIN_BONUS,
    RIVALRY_WEEK_TIE_FIRST_BONUS, RIVALRY_WEEK_TIE_SECOND_BONUS, WEEKLY_WIN_BONUS)


def remove_game_as_admin(game_id, admin_user_id):
    db = SessionLocal()
    try:
        admin = db.get(User, admin_user_id) if admin_user_id else None
        if not admin or not admin.is_admin:
            return False, "Only administrators can remove games."
        game = db.query(Game).filter(Game.id == game_id).with_for_update().first()
        if not game:
            return False, "This game no longer exists."
        week_id, week_number = game.week_id, game.week.week_number
        first_game = db.query(Game).filter(Game.week_id == week_id).order_by(Game.game_number, Game.id).first()
        if first_game.id == game.id:
            db.query(TiebreakerPick).filter(TiebreakerPick.week_id == week_id).delete(synchronize_session=False)
        db.delete(game)  # ORM cascade removes its picks and awarded points.
        db.flush()
        _recalculate_week_and_standings(db, week_id, week_number)
        db.commit()
        return True, "Game removed. Picks, points, weekly bonuses, and standings updated."
    except Exception:
        db.rollback()
        return False, "Unable to remove game. No changes were saved."
    finally:
        db.close()


def _recalculate_week_and_standings(db, week_id, week_number):
    db.query(WeeklyWinner).filter(WeeklyWinner.week_id == week_id).delete(synchronize_session=False)
    games = db.query(Game).filter(Game.week_id == week_id).order_by(Game.game_number, Game.id).all()
    users = db.query(User).all()
    if games and all(g.completed for g in games) and users:
        picks = db.query(Pick).join(Game).filter(Game.week_id == week_id).all()
        rivalry = week_number in RIVALRY_WEEK_NUMBERS
        values = {u.id: sum((int(bool(p.is_correct)) if rivalry else int(p.points_awarded or 0))
                           for p in picks if p.user_id == u.id) for u in users}
        best = max(values.values())
        tied = [uid for uid, value in values.items() if value == best]
        total = int(games[0].home_score or 0) + int(games[0].away_score or 0)
        guesses = db.query(TiebreakerPick).filter(TiebreakerPick.week_id == week_id).all()
        deviations = {p.user_id: abs(p.predicted_total - total) for p in guesses if p.user_id in tied}
        if not rivalry:
            if deviations:
                closest = min(deviations.values())
                tied = [uid for uid in tied if deviations.get(uid) == closest]
            payouts = [(uid, WEEKLY_WIN_BONUS) for uid in tied]
        elif len(tied) == 1:
            payouts = [(tied[0], RIVALRY_WEEK_WIN_BONUS)]
        else:
            ranked = sorted(tied, key=lambda uid: (deviations.get(uid, 10**9), uid))
            if len(ranked) == 2 and deviations.get(ranked[0], 10**9) == deviations.get(ranked[1], 10**9):
                payouts = [(uid, 5) for uid in ranked]
            else:
                payouts = [(ranked[0], RIVALRY_WEEK_TIE_FIRST_BONUS), (ranked[1], RIVALRY_WEEK_TIE_SECOND_BONUS)]
        for uid, bonus in payouts:
            if bonus > 0:
                db.add(WeeklyWinner(week_id=week_id, user_id=uid, bonus_points=bonus))
    db.flush()
    rows = db.query(Leaderboard).all()
    for row in rows:
        picks = db.query(Pick).filter(Pick.user_id == row.user_id).all()
        bonuses = db.query(WeeklyWinner).filter(WeeklyWinner.user_id == row.user_id).all()
        special = db.query(SpecialPick).filter(SpecialPick.user_id == row.user_id).all()
        special_bonus = db.query(SpecialBonus).filter(SpecialBonus.user_id == row.user_id).all()
        row.total_picks = len(picks)
        row.correct_picks = sum(bool(p.is_correct) for p in picks)
        row.weekly_wins = sum(b.bonus_points >= 5 for b in bonuses)
        row.total_points = (sum(int(p.points_awarded or 0) for p in picks)
                            + sum(int(b.bonus_points or 0) for b in bonuses)
                            + sum(int(p.points_awarded or 0) for p in special)
                            + sum(int(b.points or 0) for b in special_bonus))
    for rank, row in enumerate(sorted(rows, key=lambda r: (-r.total_points, r.user_id)), 1):
        row.rank = rank


def update_game_tier_as_admin(game_id, tier, admin_user_id):
    """Edit only the tier and recalculate its dependent scores atomically."""
    from services.scoring_service import get_game_points
    from utils.constants import VALID_TIERS
    db = SessionLocal()
    try:
        admin = db.get(User, admin_user_id) if admin_user_id else None
        if not admin or not admin.is_admin:
            return False, "Only administrators can edit game tiers."
        tier = str(tier or "").strip().upper()
        if tier not in VALID_TIERS:
            return False, "Choose a valid tier."
        game = db.query(Game).filter(Game.id == game_id).with_for_update().first()
        if not game:
            return False, "This game no longer exists."
        previous_tier = game.tier
        game.tier = tier
        points = get_game_points(tier, game.week.week_number)
        for pick in db.query(Pick).filter(Pick.game_id == game.id).all():
            if game.completed:
                pick.is_correct = game.winner_team_id is not None and pick.selected_team_id == game.winner_team_id
                pick.points_awarded = points if pick.is_correct else 0
            else:
                pick.is_correct = None
                pick.points_awarded = 0
        db.flush()
        _recalculate_week_and_standings(db, game.week_id, game.week.week_number)
        db.add(SystemLog(log_type="admin_tier_change", message=(
            f"Admin {admin.id} changed game {game.id} in week {game.week.week_number} "
            f"from {previous_tier} to {tier}. Points and bonuses recalculated."
        )))
        db.commit()
        return True, "Tier saved. Game points, weekly bonuses, and standings updated."
    except Exception:
        db.rollback()
        return False, "Unable to update tier. No changes were saved."
    finally:
        db.close()


def update_game_details_as_admin(
    game_id,
    admin_user_id,
    tier,
    sport,
    home_team_id,
    away_team_id,
    kickoff_time=None,
    espn_event_id=None,
):
    """Edit an existing game in place without silently invalidating picks."""
    from services.scoring_service import get_game_points
    from utils.constants import VALID_TIERS

    db = SessionLocal()
    try:
        admin = db.get(User, admin_user_id) if admin_user_id else None
        if not admin or not admin.is_admin:
            return False, "Only administrators can edit games."

        game = db.query(Game).filter(Game.id == game_id).with_for_update().first()
        if not game:
            return False, "This game no longer exists."

        tier = str(tier or "").strip().upper()
        sport = str(sport or "ncaa").strip().lower()
        if tier not in VALID_TIERS:
            return False, "Choose a valid tier."

        matchup_changed = (
            game.home_team_id != home_team_id
            or game.away_team_id != away_team_id
            or (game.sport or "ncaa").lower() != sport
        )

        picks = db.query(Pick).filter(Pick.game_id == game.id).all()
        if matchup_changed and picks:
            return False, (
                "This matchup already has picks. Remove/recreate the game only if you "
                "intend to remove those picks; otherwise keep the same teams."
            )

        if matchup_changed and (game.locked or game.completed):
            return False, "A locked or completed game cannot have its matchup changed."

        previous_tier = game.tier
        game.tier = tier
        game.sport = sport
        game.home_team_id = home_team_id
        game.away_team_id = away_team_id
        game.kickoff_time = kickoff_time
        game.espn_event_id = espn_event_id
        game.source = "espn" if espn_event_id else "manual"

        if not game.completed:
            game.home_score = 0
            game.away_score = 0
            game.winner_team_id = None
            game.game_status = "Scheduled"

            # Correcting a bad ESPN link/date may move kickoff back into the
            # future. Release this game's picks so users can edit them again.
            if kickoff_time is not None and kickoff_time > datetime.utcnow():
                game.locked = False
                for pick in picks:
                    pick.locked = False

        if previous_tier != tier and picks:
            points = get_game_points(tier, game.week.week_number)
            for pick in picks:
                if game.completed:
                    pick.is_correct = (
                        game.winner_team_id is not None
                        and pick.selected_team_id == game.winner_team_id
                    )
                    pick.points_awarded = points if pick.is_correct else 0
                else:
                    pick.is_correct = None
                    pick.points_awarded = 0

        db.flush()
        _recalculate_week_and_standings(db, game.week_id, game.week.week_number)
        db.add(SystemLog(
            log_type="admin_game_edit",
            message=(
                f"Admin {admin.id} edited game {game.id} in week "
                f"{game.week.week_number}; matchup_changed={matchup_changed}."
            ),
        ))
        db.commit()
        return True, "Game saved."
    except Exception as error:
        db.rollback()
        print(f"admin game edit error: {error}")
        return False, "Unable to update game. No changes were saved."
    finally:
        db.close()


def game_closed_for_picks(game):
    """A game accepts late admin picks only after its normal entry window closes."""
    return bool(
        game.completed or game.locked
        or (game.kickoff_time is not None and datetime.utcnow() >= game.kickoff_time)
    )


def add_late_pick_as_admin(game_id, user_id, selected_team_id, admin_user_id):
    """Record a missing current-week pick, including scoring and an audit entry."""
    from services.scoring_service import get_game_points

    db = SessionLocal()
    try:
        admin = db.get(User, admin_user_id) if admin_user_id else None
        if not admin or not admin.is_admin:
            return False, "Only administrators can add late picks."

        game = db.query(Game).filter(Game.id == game_id).with_for_update().first()
        if not game:
            return False, "This game no longer exists."
        current_week = (
            db.query(Week).join(Game, Game.week_id == Week.id)
            .group_by(Week.id).order_by(Week.week_number.desc()).first()
        )
        if not current_week or game.week_id != current_week.id:
            return False, "Late picks can only be added for the current week."
        if not game_closed_for_picks(game):
            return False, "This game is still open for normal picks."
        if not user_id or not db.get(User, user_id):
            return False, "Select a valid player."
        if selected_team_id not in (game.away_team_id, game.home_team_id):
            return False, "Select one of the two teams in this game."
        if db.query(Pick).filter(Pick.user_id == user_id, Pick.game_id == game.id).first():
            return False, "This player already has a pick for this game."

        correct = None
        points = 0
        if game.completed:
            correct = game.winner_team_id is not None and selected_team_id == game.winner_team_id
            if correct:
                points = get_game_points(game.tier, current_week.week_number)
        db.add(Pick(
            user_id=user_id,
            game_id=game.id,
            selected_team_id=selected_team_id,
            locked=True,
            is_correct=correct,
            points_awarded=points,
        ))
        db.flush()
        _recalculate_week_and_standings(db, current_week.id, current_week.week_number)
        db.add(SystemLog(
            log_type="admin_late_pick",
            message=(
                f"Admin {admin.id} added a late pick for user {user_id}, "
                f"game {game.id}, week {current_week.week_number}, team {selected_team_id}."
            ),
        ))
        db.commit()
        return True, "Late pick saved. Points and standings updated."
    except Exception as error:
        db.rollback()
        print(f"admin late pick error: {error}")
        return False, "Unable to save late pick. No changes were saved."
    finally:
        db.close()
