import { Link, NavLink, useNavigate } from "react-router-dom";
import { useAuth } from "../auth";

const linkBase =
  "px-3 py-2 rounded-lg text-sm font-medium transition-colors";

export default function Navbar() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();

  const handleLogout = () => {
    logout();
    navigate("/login", { replace: true });
  };

  return (
    <header className="sticky top-0 z-10 border-b border-slate-800/80 bg-[#0a0e17]/80 backdrop-blur">
      <div className="mx-auto flex w-full max-w-6xl items-center justify-between px-4 py-3">
        <Link to="/" className="flex items-center gap-2">
          <span className="grid h-8 w-8 place-items-center rounded-lg bg-brand-600 text-sm font-bold text-white">
            ₿
          </span>
          <span className="text-base font-semibold text-white">
            Cloud Cost Detective
          </span>
        </Link>

        <nav className="flex items-center gap-1">
          <NavLink
            to="/"
            end
            className={({ isActive }) =>
              `${linkBase} ${
                isActive
                  ? "bg-slate-800 text-white"
                  : "text-slate-400 hover:text-white hover:bg-slate-800/60"
              }`
            }
          >
            Dashboard
          </NavLink>
          <NavLink
            to="/history"
            className={({ isActive }) =>
              `${linkBase} ${
                isActive
                  ? "bg-slate-800 text-white"
                  : "text-slate-400 hover:text-white hover:bg-slate-800/60"
              }`
            }
          >
            History
          </NavLink>

          <div className="mx-2 hidden h-5 w-px bg-slate-700 sm:block" />

          {user && (
            <span className="hidden text-sm text-slate-400 sm:inline">
              {user.email}
            </span>
          )}
          <button
            onClick={handleLogout}
            className="ml-2 rounded-lg border border-slate-700 px-3 py-2 text-sm font-medium text-slate-300 transition-colors hover:border-slate-500 hover:text-white"
          >
            Log out
          </button>
        </nav>
      </div>
    </header>
  );
}
