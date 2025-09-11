# -*- coding: utf-8 -*-
# Copyright (c) 2015, Matt Boyer
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
#     1. Redistributions of source code must retain the above copyright notice,
#     this list of conditions and the following disclaimer.
#
#     2. Redistributions in binary form must reproduce the above copyright
#     notice, this list of conditions and the following disclaimer in the
#     documentation and/or other materials provided with the distribution.
#
#     3. Neither the name of the copyright holder nor the names of its
#     contributors may be used to endorse or promote products derived from this
#     software without specific prior written permission.
#
#     THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS
#     IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO,
#     THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR
#     PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
#     CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
#     EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
#     PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR
#     PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
#     LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING
#     NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
#     SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
#
"""
Port of git-guilt to Python
"""
from __future__ import print_function

import re
import os
import subprocess
import tempfile
import collections
import functools
import sys
# Terminal stuff
import fcntl
import termios
import struct
import unicodedata


class GitError(Exception):
    pass


class GitRunner(object):
    _toplevel_args = ['rev-parse', '--show-toplevel']
    _version_args = ['--version']
    _git_executable = 'git'
    _min_binary_ver = (1, 7, 2)

    def __init__(self):
        self._git_toplevel = None
        self._get_git_root()
        self.version = self._get_git_version()

    def git_supports_binary_diff(self):
        for min_supported, cur in zip(GitRunner._min_binary_ver, self.version):
            if cur > min_supported:
                return True
            elif cur < min_supported:
                return False
        return True

    def _get_git_version(self):
        def version_string_to_tuple(ver_string):
            try:
                return tuple([int(v) for v in ver_string.split('.')])
            except ValueError:
                raise GitError("Malformed Git version")

        raw_version = self.run_git(GitRunner._version_args)
        version_re = re.compile(r'^git version (\d+.\d+.\d+)')

        if raw_version and 1 == len(raw_version):
            match = version_re.match(raw_version[0])
            if match:
                return version_string_to_tuple(match.group(1))

        raise GitError("Couldn't determine Git version %s" % raw_version)

    def _get_git_root(self):
        # We should probably go beyond just finding the root dir for the Git
        # repo and do some sanity-checking on git itself
        top_level_dir = self.run_git(GitRunner._toplevel_args)
        self._git_toplevel = top_level_dir[0]

    def run_git(self, args, git_env=None):
        '''
        Runs the git executable with the arguments given and returns a list of
        lines produced on its standard output.
        '''

        popen_kwargs = {
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
        }

        if git_env:
            popen_kwargs['env'] = git_env

        if self._git_toplevel:
            popen_kwargs['cwd'] = self._git_toplevel

        git_process = subprocess.Popen(
            [GitRunner._git_executable] + args,
            **popen_kwargs
        )

        try:
            out, err = git_process.communicate()
            git_process.wait()
        except Exception as e:
            raise GitError("Couldn't run 'git {args}':{newline}{ex}".format(
                args=' '.join(args),
                newline=os.linesep,
                ex=str(e)
            ))

        if (0 != git_process.returncode) or err:
            if err:
                err = err.decode('utf_8')
            raise GitError("'git {args}' failed with:{newline}{err}".format(
                args=' '.join(args),
                newline=os.linesep,
                err=err
            ))

        if not out:
            raise ValueError("No output")

        return out.decode('utf_8').splitlines()

    def get_delta_files(self, since_rev, until_rev):
        '''
        Returns a list of files which have been modified between since_rev and
        until_rev.

        :param since_rev: the old Git revision
        :type since_rev: str
        :param until_rev: the new Git revision
        :type until_rev: str
        :return: A `(text_files, binary_files)` tuple
        :rtype: tuple
        '''

        # We wanna take note of binary files and process them differently
        text_files = set()
        binary_files = set()

        diff_args = ['diff', '-z', '--numstat', since_rev]
        if until_rev:
            diff_args.append(until_rev)

        num_stat_lines = self.run_git(diff_args)
        num_stat_lines = num_stat_lines[0].split(chr(0))
        if 0 == len(num_stat_lines):
            raise ValueError()
        if not num_stat_lines[-1]:
            num_stat_lines = num_stat_lines[:-1]

        for num_stat_line in num_stat_lines:
            (additions, deletions, file_name) = num_stat_line.split('\t')
            if ('-', '-') == (additions, deletions):
                binary_files.add(file_name)
            else:
                text_files.add(file_name)

        return (text_files, binary_files)

    def populate_tree(self, rev):
        # We need to detect submodules/non-blobs
        ls_tree_args = ['ls-tree', '-r', '--', rev]
        paths = set()

        lines = self.run_git(ls_tree_args)
        for line in lines:
            _, object_type, _ = line.split('\t')[0].split()
            path = line.split('\t')[1]
            if 'blob' != object_type:
                continue
            paths.add(path)

        return paths


class VersionedFile(object):

    def __init__(self, path, revision):
        self.repo_path = path
        self.git_revision = revision

    def __repr__(self):
        return "<VersionedFile {rev}:{path}>".format(
            rev=self.git_revision,
            path=self.repo_path
        )

    def __eq__(self, rhs):
        return (rhs.repo_path and rhs.repo_path) == self.repo_path and \
            (rhs.git_revision and rhs.git_revision) == self.git_revision


class BlameTicket(object):
    '''A queued blame. This is a TODO item, really'''
    _author_regex = re.compile(r'^[^(]*\((.*?) \d{4}-\d{2}-\d{2}')

    def __init__(self, bucket, versioned_file, args):

        self.bucket = bucket
        self.versioned_file = versioned_file
        self.args = args

        self.config_pairs = dict()
        self.config_pairs['user.name'] = 'foo'
        self.config_pairs['user.email'] = 'bar@example.com'

    def __eq__(self, blame):
        return (self.bucket is blame.bucket) \
            and (self.versioned_file == blame.versioned_file) \
            and (self.bucket == blame.bucket)

    def _format_config(self):
        git_config_params = list()
        for key, value in sorted(self.config_pairs.items()):
            git_config_params.append("'{config_key}={config_value}'".format(
                config_key=key,
                config_value=value
            ))
        return ' '.join(git_config_params)

    def blame_args(self):
        blame_args = [
            'blame',
            '--encoding=utf-8',
            '--',
            self.versioned_file.repo_path
        ]

        if self.args.email:
            blame_args.insert(1, '--show-email')
        if self.versioned_file.git_revision:
            blame_args.append(self.versioned_file.git_revision)
        return blame_args

    def blame_env(self):
        environment = dict()
        if self.config_pairs:
            environment['GIT_CONFIG_PARAMETERS'] = self._format_config()
        environment['GIT_CONFIG_NOSYSTEM'] = 'true'
        return environment


class TextBlameTicket(BlameTicket):
    def __init__(self, runner, bucket, versioned_file, args):
        super(TextBlameTicket, self).__init__(bucket, versioned_file, args)
        self.runner = runner

    def __repr__(self):
        return "<TextBlame {rev}:\"{path}\">".format(
            rev=self.versioned_file.git_revision,
            path=self.versioned_file.repo_path,
        )

    def process(self):
        '''
        Updates the bucket with a tally of the ownership of LOCs in this file
        '''

        try:
            lines = self.runner.run_git(
                self.blame_args(),
                git_env=self.blame_env(),
            )
        except GitError as ge:
            if 'no such path ' in str(ge):
                return None
            else:
                raise ge
        # It may happen that a binary file isn't marked as such by Git.
        # When that happens, we'll process any file content that appears in
        # Git's output (eg. for git-blame) as if it were a text file but there
        # is no guarantee that the file's bytes will be valid UTF8-encoded
        # Unicode text.
        # We should fail gracefully in that event.
        except UnicodeError:
            raise GitError(
                "Invalid text encoding in blame output of {f}. "
                "This may be caused by a mislabeled binary file.".format(
                    f=self.versioned_file)
                )
        except ValueError as ve:
            # Not having any output is actually OK if we have an empty file
            if 'no output' in str(ve).lower():
                return

        for line in lines:
            matches = BlameTicket._author_regex.match(line)
            if matches:
                line_author = matches.group(1).strip()
                self.bucket[line_author] += 1


class BinaryBlameTicket(BlameTicket):
    def __init__(self, runner, bucket, versioned_file, args):
        super(BinaryBlameTicket, self).__init__(bucket, versioned_file, args)
        self.runner = runner

        binary_git_config_dict = dict()
        binary_git_config_dict['diff.binary_blame.textconv'] = 'xxd -p -c1'
        binary_git_config_dict['diff.binary_blame.cachetextconv'] = 'true'

        self.config_pairs.update(binary_git_config_dict)
        self.temp_gitattributes_file = None

    def __repr__(self):
        return "<BinaryBlame {rev}:\"{path}\">".format(
            rev=self.versioned_file.git_revision,
            path=self.versioned_file.repo_path,
        )

    def process(self):
        '''
        Updates the bucket with a tally of the ownership of bytes in this
        binary file
        '''

        with tempfile.NamedTemporaryFile(delete=True) as temp_file:
            try:
                # We need to prepare the gitattributes file
                temp_file.write(
                    ("{binary_path} diff=binary_blame".format(
                        binary_path=self.versioned_file.repo_path
                    ) + os.linesep).encode('utf_8')
                )
                temp_file.flush()
                self.config_pairs.update({
                    'core.attributesfile': temp_file.name
                })
                lines = self.runner.run_git(
                    self.blame_args(),
                    git_env=self.blame_env()
                )
            except GitError as ge:
                if 'no such path ' in str(ge):
                    return None
                else:
                    raise ge
            except ValueError as ve:
                # Not having any output is actually OK if we have an empty file
                if 'no output' in str(ve).lower():
                    return

        for line in lines:
            matches = BlameTicket._author_regex.match(line)
            if matches:
                line_author = matches.group(1).strip()
                self.bucket[line_author] += 1


class Formatter(object):
    _CSI = '\x1b['
    _green = _CSI + '32m'
    _red = _CSI + '31m'
    _normal = _CSI + '0m'
    _default_width = 80

    def __init__(self, *deltas):
        """Initialize formatter with delta collections"""
        self.deltas = []
        for delta_collection in deltas:
            self.deltas.extend(delta_collection)
        
        # Calculate terminal width
        try:
            self.terminal_width = self._get_tty_width()
        except:
            self.terminal_width = self._default_width

    @staticmethod
    def term_width(unicode_string):
        """Calculate the terminal width of a unicode string"""
        width = 0
        for char in unicode_string:
            # Get the width of each character
            if unicodedata.east_asian_width(char) in ('F', 'W'):
                width += 2
            else:
                width += 1
        return width

    def red(self, text):
        """Return text colored red"""
        return self._red + text + self._normal

    def green(self, text):
        """Return text colored green"""
        return self._green + text + self._normal

    @property
    def longest_name(self):
        """Find the longest author name in all deltas"""
        if not self.deltas:
            return 0
        return max(self.term_width(delta.author) for delta in self.deltas)

    @property
    def longest_count(self):
        """Find the longest count string in all deltas"""
        if not self.deltas:
            return 0
        return max(len(str(abs(delta.count))) for delta in self.deltas)

    @property
    def longest_bargraph(self):
        """Calculate the longest possible bargraph width"""
        return self.bargraph_max_width

    @property
    def bargraph_max_width(self):
        """Calculate maximum width available for bargraph"""
        # Terminal width minus space for name, count, and padding
        reserved_space = self.longest_name + self.longest_count + 6  # spaces and symbols
        return max(10, self.terminal_width - reserved_space)

    @staticmethod
    def terminal_output(content, stream):
        """Output content to the specified stream"""
        print(content, file=stream)

    def _get_tty_width(self):
        """Get terminal width using termios"""
        try:
            # Get terminal size
            s = struct.pack('HHHH', 0, 0, 0, 0)
            t = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, s)
            rows, cols, _, _ = struct.unpack('HHHH', t)
            return cols
        except:
            return self._default_width

    def show_guilt_stats(self, deltas):
        """Display formatted statistics for the given deltas"""
        if not deltas:
            return
        
        for delta in deltas:
            formatted_line = self.format(delta)
            self.terminal_output(formatted_line, sys.stdout)

    def _scale_bargraph(self, graph_width):
        """Scale bargraph based on maximum count and available width"""
        if not self.deltas:
            return 1.0
        
        max_count = max(abs(delta.count) for delta in self.deltas)
        if max_count == 0:
            return 1.0
        
        return float(graph_width) / float(max_count)

    def format(self, delta):
        """Format a delta for display"""
        if isinstance(delta, BinaryDelta):
            return self._format_byte_delta(delta)
        else:
            return self._format_loc_delta(delta)

    def _format_loc_delta(self, delta):
        """Format a line-of-code delta"""
        # Create the bargraph
        scale = self._scale_bargraph(self.bargraph_max_width)
        bar_length = int(abs(delta.count) * scale)
        
        if delta.count > 0:
            # Positive change (additions) - green
            bar = '+' * bar_length
            colored_bar = self.green(bar)
            count_str = '+' + str(delta.count)
            colored_count = self.green(count_str)
        elif delta.count < 0:
            # Negative change (deletions) - red  
            bar = '-' * bar_length
            colored_bar = self.red(bar)
            count_str = str(delta.count)
            colored_count = self.red(count_str)
        else:
            # No change
            bar = ''
            colored_bar = ''
            count_str = '0'
            colored_count = count_str
        
        # Format: "author | count bar"
        padding = ' ' * (self.longest_name - self.term_width(delta.author))
        count_padding = ' ' * (self.longest_count - len(count_str.lstrip('+')))
        
        return "{author}{padding} |{count_padding}{colored_count} {colored_bar}".format(
            author=delta.author,
            padding=padding,
            count_padding=count_padding,
            colored_count=colored_count,
            colored_bar=colored_bar
        )

    def _format_byte_delta(self, delta):
        """Format a binary byte delta"""
        # Similar to LOC formatting but for bytes
        scale = self._scale_bargraph(self.bargraph_max_width)
        bar_length = int(abs(delta.count) * scale)
        
        if delta.count > 0:
            # Positive change (additions) - green
            bar = '+' * bar_length
            colored_bar = self.green(bar)
            count_str = '+' + str(delta.count)
            colored_count = self.green(count_str)
        elif delta.count < 0:
            # Negative change (deletions) - red
            bar = '-' * bar_length
            colored_bar = self.red(bar)
            count_str = str(delta.count)
            colored_count = self.red(count_str)
        else:
            # No change
            bar = ''
            colored_bar = ''
            count_str = '0'
            colored_count = count_str
        
        # Format: "author | count bar"
        padding = ' ' * (self.longest_name - self.term_width(delta.author))
        count_padding = ' ' * (self.longest_count - len(count_str.lstrip('+')))
        
        return "{author}{padding} |{count_padding}{colored_count} {colored_bar}".format(
            author=delta.author,
            padding=padding,
            count_padding=count_padding,
            colored_count=colored_count,
            colored_bar=colored_bar
        )


class Delta(object):
    '''
    Keeps track of an author's share in the ownership of text file LOCs across
    all files in the repository.
    '''

    def __init__(self, author, since, until):
        self.author = author
        self.since_locs = since
        self.until_locs = until

    def __repr__(self):
        return "<Delta \"{author}\": {count} ({since}->{until})>".format(
            author=self.author,
            count=self.count,
            since=self.since_locs,
            until=self.until_locs,
        )

    @property
    def count(self):
        return self.until_locs - self.since_locs

    def __eq__(self, rhs):
        return (self.author == rhs.author) \
            and (self.count == rhs.count)

    def __ne__(self, rhs):
        return not (self == rhs)

    def __lt__(self, rhs):
        if self.count > rhs.count:
            return True
        elif self.count == rhs.count:
            # Compare the authors' names
            return self.author < rhs.author
        else:
            return False

    def __le__(self, rhs):
        return (self < rhs) or (self == rhs)

    def __gt__(self, delta):
        if self.count < delta.count:
            return True
        elif self.count == delta.count:
            # Compare the authors' names
            return self.author > delta.author
        else:
            return False

    def __ge__(self, rhs):
        return (self > rhs) or (self == rhs)


class BinaryDelta(Delta):
    '''
    Keeps track of an author's share in the ownership of binary file bytes
    across all files in the repository.
    '''

    def __init__(self, author, since, until):
        super(BinaryDelta, self).__init__(author, since, until)

    def __repr__(self):
        return "<BinaryDelta \"{author}\": {count} ({since}->{until})>".format(
            author=self.author,
            count=self.count,
            since=self.since_locs,
            until=self.until_locs,
        )


class PyGuilt(object):
    '''
    Implements the ownership tracking logic
    '''

    def __init__(self):
        self.parser = setup_argparser()
        self.args = None

        # Job queue for the 'git blame' executions
        self.blame_jobs = list()

        # Set up ownership buckets for the "since" and "until" revisions
        # Note: binary and text ownership are fundamentally different (you
        # can't compare LOCs and individual bytes) and so should be accounted
        # for separately
        self.loc_ownership_since = collections.defaultdict(int)
        self.loc_ownership_until = collections.defaultdict(int)

        self.byte_ownership_since = collections.defaultdict(int)
        self.byte_ownership_until = collections.defaultdict(int)

        # The relative change in ownership of text file LOCs/binary file byte
        # for every author. The objects in these lists can be sorted sensibly
        self.loc_deltas = list()
        self.byte_deltas = list()

        # Dictionary
        # - keys are the "since" and "until" Git revision pointers
        # given on the CLI
        # - values are sets of relative paths (as unicode strings) for all
        # regular files present in the repo for that revision
        self.trees = dict()

        # Helper objects
        try:
            self.runner = GitRunner()
        except GitError:
            # Do something appropriate
            Formatter.terminal_output(
                "Could not initialise GitRunner - please run from a "
                "Git repository.",
                sys.stderr
            )
            raise SystemExit(1)

    def process_args(self):
        self.args = self.parser.parse_args()
        if not (self.args.since and self.args.until):
            raise GitError(self.parser.format_usage())

    def populate_trees(self):
        '''
        Populates self.tree with the set of regular files present in the
        version of the repo described by self.args.since and self.args.until
        '''

        self.trees[self.args.since] = self.runner.populate_tree(
            self.args.since
        )
        self.trees[self.args.until] = self.runner.populate_tree(
            self.args.until
        )

    def map_blames(self):
        '''
        Discovers the set of files that have changed between the Git revision
        pointed to by the `since` CLI arg and the `until` Git revision

        For each file, adds a blame ticket to self.blame_jobs of the
        appropriate type (text or binary) for the since and until revision.
        '''

        text_files, binary_files = self.runner.get_delta_files(
            self.args.since, self.args.until
        )

        for repo_path in sorted(text_files):
            self.blame_jobs.append(
                TextBlameTicket(
                    self.runner,
                    self.loc_ownership_since,
                    VersionedFile(repo_path, self.args.since),
                    self.args
                )
            )

            self.blame_jobs.append(
                TextBlameTicket(
                    self.runner,
                    self.loc_ownership_until,
                    VersionedFile(repo_path, self.args.until),
                    self.args
                )
            )

        if self.runner.git_supports_binary_diff():
            for repo_path in sorted(binary_files):
                self.blame_jobs.append(
                    BinaryBlameTicket(
                        self.runner,
                        self.byte_ownership_since,
                        VersionedFile(repo_path, self.args.since),
                        self.args
                    )
                )

                self.blame_jobs.append(
                    BinaryBlameTicket(
                        self.runner,
                        self.byte_ownership_until,
                        VersionedFile(repo_path, self.args.until),
                        self.args
                    )
                )

        # Process all blame tickets in the self.blame_jobs queue
        # TODO This should be made parallel
        for blame in self.blame_jobs:
            # FIXME This should be moved to the job enqueueing routine -
            # there's no point having jobs we're not gonna process
            if blame.versioned_file.repo_path in \
                    self.trees[blame.versioned_file.git_revision]:
                blame.process()

    def _reduce_since_text_blame(self, deltas, since_blame):
        author, loc_count = since_blame
        until_loc_count = self.loc_ownership_until[author] or 0
        deltas.append(Delta(author, loc_count, until_loc_count))
        return deltas

    def _reduce_since_byte_blame(self, deltas, since_blame):
        author, byte_count = since_blame
        until_byte_count = self.byte_ownership_until[author] or 0
        deltas.append(BinaryDelta(author, byte_count, until_byte_count))
        return deltas

    def _reduce_until_text_blame(self, deltas, until_blame):
        author, loc_count = until_blame
        if author not in self.loc_ownership_since:
            # We have a new author
            deltas.append(Delta(author, 0, loc_count))
        return deltas

    def _reduce_until_byte_blame(self, deltas, until_blame):
        author, byte_count = until_blame
        if author not in self.byte_ownership_since:
            # We have a new author
            deltas.append(BinaryDelta(author, 0, byte_count))
        return deltas

    def reduce_blames(self):
        self._reduce_text_blames()
        self._reduce_byte_blames()

    def _reduce_text_blames(self):
        self.loc_deltas = functools.reduce(
            self._reduce_since_text_blame,
            self.loc_ownership_since.items(),
            self.loc_deltas
        )

        self.loc_deltas = functools.reduce(
            self._reduce_until_text_blame,
            self.loc_ownership_until.items(),
            self.loc_deltas
        )
        self.loc_deltas.sort()

    def _reduce_byte_blames(self):
        self.byte_deltas = functools.reduce(
            self._reduce_since_byte_blame,
            self.byte_ownership_since.items(),
            self.byte_deltas
        )

        self.byte_deltas = functools.reduce(
            self._reduce_until_byte_blame,
            self.byte_ownership_until.items(),
            self.byte_deltas
        )

        self.byte_deltas.sort()

    def run(self):
        try:
            self.process_args()
        except GitError as ex:
            Formatter.terminal_output(str(ex), sys.stderr)
            return 1
        else:
            self.populate_trees()
            self.map_blames()
            self.reduce_blames()

            formatter = Formatter(self.loc_deltas, self.byte_deltas)
            formatter.show_guilt_stats(self.loc_deltas)
            if self.byte_deltas:
                if self.loc_deltas:
                    Formatter.terminal_output('---', sys.stdout)
                formatter.show_guilt_stats(self.byte_deltas)
            return 0


def setup_argparser():
    '''
    Returns an instance of argparse.ArgumentParser for git-guilt
    '''
    import argparse

    parser = argparse.ArgumentParser(
        prog='git guilt',
        description='''
git-guilt is a custom tool written for git(1). It provides
information regarding the transfer of ownership between two
revisions of a repository.
        '''.strip(),
        epilog='''
Please note that git-guilt needs git >= 1.7.2 in order to process binary files.
        '''.strip()
    )
    parser.add_argument(
        '-e', '--email',
        action='store_true',
        help='Causes git-guilt to report transfers of ownership using '
        'authors\' email addresses instead of their names',
    )

    # TODO Surely there can be sensible defaults for the since and until revs
    parser.add_argument(
        'since',
        metavar='since',
        nargs='?',
        help='The revision starting from which the transfer of blame should '
        'be reported',
    )
    parser.add_argument(
        'until',
        metavar='until',
        nargs='?',
        help='The revision until which the transfer of blame should be '
        'reported',
    )
    return parser


def main():
    sys.exit(PyGuilt().run())


if '__main__' == __name__:
    main()
