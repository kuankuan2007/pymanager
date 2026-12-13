import pytest
import secrets
from manage import commands, logging
from manage.exceptions import ArgumentError, NoInstallsError


def test_pymanager_help_command(assert_log):
    cmd = commands.HelpCommand([commands.HelpCommand.CMD], None)
    cmd.execute()
    assert_log(
        assert_log.skip_until(r"Python installation manager \d+\.\d+.*"),
        assert_log.skip_until(".*pymanager-pytest exec -V.*"),
        assert_log.skip_until(".*pymanager-pytest exec -3.*"),
        assert_log.skip_until(".*pymanager-pytest install.*"),
        assert_log.skip_until(".*pymanager-pytest list.*"),
        assert_log.skip_until(".*pymanager-pytest uninstall.*"),
    )


def test_py_help_command(assert_log, monkeypatch):
    monkeypatch.setattr(commands, "EXE_NAME", "py")
    cmd = commands.HelpCommand([commands.HelpCommand.CMD], None)
    cmd.execute()
    assert_log(
        assert_log.skip_until(r"Python installation manager \d+\.\d+.*"),
        assert_log.skip_until(".*pymanager-pytest -V.*"),
        assert_log.skip_until(".*pymanager-pytest -3.*"),
        assert_log.skip_until(".*py install.*"),
        assert_log.skip_until(".*py list.*"),
        assert_log.skip_until(".*py uninstall.*"),
    )


def test_help_with_error_command(assert_log):
    expect = secrets.token_hex(16)
    cmd = commands.HelpWithErrorCommand(
        [commands.HelpWithErrorCommand.CMD, expect, "-v", "-q"],
        None
    )
    cmd.execute()
    assert_log(
        assert_log.skip_until(f".*Unknown command: pymanager-pytest {expect} -v -q.*"),
        r"Python installation manager \d+\.\d+.*",
        assert_log.skip_until(f"The command .*?pymanager-pytest {expect} -v -q.*"),
    )


def test_exec_with_literal_default():
    cmd = commands.load_default_config(None)
    try:
        assert cmd.get_install_to_run("default", None)
    except ValueError:
        # This is our failure case!
        raise
    except NoInstallsError:
        # This is also an okay result, if the default runtime isn't installed
        pass


def test_legacy_list_command(assert_log, patched_installs):
    cmd = commands.ListLegacyCommand(["--list"])
    cmd.show_welcome()
    cmd.execute()
    assert_log(
        # Ensure welcome message is suppressed
        assert_log.not_logged(r"Python installation manager.+"),
        # Should have a range of values shown, we don't care too much
        assert_log.skip_until(r" -V:2\.0\[-64\]\s+Python.*"),
        assert_log.skip_until(r" -V:3\.0a1-32\s+Python.*"),
    )


def test_legacy_list_command_args():
    with pytest.raises(ArgumentError):
        commands.ListLegacyCommand(["--list", "--help"])


def test_uninstall_cleanup_arg(assert_log):
    cmd = commands.UninstallCommand(
        ["uninstall", "--cleanup", "--yes"]
    )

    assert cmd.cleanup
    assert not cmd.purge
    assert not cmd.confirm
    assert not cmd.args

    prompt = "This prompt should be bypassed"
    assert cmd.ask_yn(prompt)
    assert_log(assert_log.not_logged(prompt))


def test_legacy_listpaths_command_help(assert_log, patched_installs):
    cmd = commands.ListPathsLegacyCommand(["--list-paths"])
    cmd.help()
    assert_log(
        assert_log.skip_until(r".*List command.+py list.+"),
    )


def test_install_command_args():
    # This is not meant to be exhaustive test of every possible option, but
    # should cover all of the code paths in BaseCommand.__init__.
    for args in [
        ["-v", "-y"],
        ["--v", "--y"],
        ["/v", "/y"],
    ]:
        cmd = commands.InstallCommand(args)
        assert cmd.log_level == logging.VERBOSE
        assert not cmd.confirm

    for args in [
        ["--log", "C:\\LOG.txt"],
        ["/log", "C:\\LOG.txt"],
        ["--log:C:\\LOG.txt"],
        ["--log=C:\\LOG.txt"],
    ]:
        cmd = commands.InstallCommand(args)
        assert cmd.log_file == "C:\\LOG.txt"


def test_install_file_command_args(tmp_path):
    package = tmp_path / "python package.zip"
    catalog = tmp_path / "package.cat"
    target = tmp_path / "target"

    cmd = commands.InstallCommand([
        "install", "--file", str(package), "--cat-file", str(catalog),
        "--target", str(target), "--force",
    ])
    assert str(cmd.file).startswith("file:")
    assert str(cmd.cat_file).startswith("file:")
    assert cmd.target == commands.Path(target).absolute()
    assert cmd.force

    cmd = commands.InstallCommand(["install", "--file=https://example.com/python.zip"])
    assert cmd.file == "https://example.com/python.zip"

    with pytest.raises(ArgumentError, match="only be used with --file"):
        commands.InstallCommand(["install", "--cat-file", str(catalog)])

    with pytest.raises(ArgumentError, match="runtime tags"):
        commands.InstallCommand(["install", "--file", str(package), "3.13"])

    with pytest.raises(ArgumentError, match="--source"):
        commands.InstallCommand([
            "install", "--file", str(package), "--source", "https://example.com/index.json",
        ])

    with pytest.raises(ArgumentError, match="--download"):
        commands.InstallCommand([
            "install", "--file", str(package), "--download", str(tmp_path / "bundle"),
        ])

    with pytest.raises(ArgumentError, match="--by-id"):
        commands.InstallCommand(["install", "--file", str(package), "--by-id"])

    with pytest.raises(ArgumentError, match="Expected a value for --file"):
        commands.InstallCommand(["install", "--file"])

    with pytest.raises(ArgumentError, match="Expected a value for --cat-file"):
        commands.InstallCommand([
            "install", "--file", str(package), "--cat-file",
        ])

    with pytest.raises(ArgumentError, match="non-empty package"):
        commands.InstallCommand(["install", "--file", ""])

    with pytest.raises(ArgumentError, match="non-empty catalog"):
        commands.InstallCommand(["install", "--file", str(package), "--cat-file", ""])


def test_install_file_paths_are_uri_encoded(tmp_path):
    from manage.urlutils import file_url_to_path

    package = tmp_path / "python %20 #test.zip"
    catalog = tmp_path / "catalog %25 #test.cat"
    cmd = commands.InstallCommand([
        "install", "--file", str(package), "--cat-file", str(catalog),
    ])

    assert commands.Path(file_url_to_path(cmd.file)) == commands.Path(package)
    assert commands.Path(file_url_to_path(cmd.cat_file)) == commands.Path(catalog)
    assert "%2520" in cmd.file
    assert "%23" in cmd.file
    assert "%2525" in cmd.cat_file


def test_install_help_documents_direct_file_mode(assert_log):
    commands.InstallCommand(["install", "--help"]).help()
    help_text = next(message for message, _ in assert_log if "Install command" in message)
    assert "--file=<URI|PATH>" in help_text
    assert "If omitted, signature and archive hash checks are skipped." in help_text
